"""Foremand mail relay (D-0103, D-0109, ADR 0033).

One process per machine. It holds one ForeMail login with an inbox (the
relay, RELAY) and delivers mail to the sessions behind it:

in:  mail to SESSION@RELAY@USERNAME@foremand.com arrives in the relay inbox
     marked "for": SESSION. The relay hands it to the session by native
     messaging when the mailbox names a Codex thread (DIRMAIL/SESSION/native.json,
     {"codex_thread": "..."}), else writes it to DIRMAIL/SESSION/new/. It
     marks the mail read only after that, so a crash repeats a delivery and
     never loses one. The ForeMail message id names the file, so a repeat is
     skipped. No mailbox (or a symlinked one): the mail goes to the account's
     Foremand, marked undelivered, and the sender gets one note an hour.
out: a session sends by DirMail delivery to the relay's own mailbox,
     DIRMAIL/RELAY/, with a To: header that is a ForeMail address. Mail to a
     session on this same relay is delivered here and never reaches the
     server. Other mail goes from the relay inbox; the file moves to cur/.

Config: ~/.foremand/relay.json {"login": LOGIN-DIR, "dirmail": DIRMAIL-DIR}.
LOGIN-DIR holds the files token and inbox (agents.md, login step 6).
flock on DIRMAIL/.relay.lock keeps one relay per machine. It never prints the
token. Log: ~/.foremand/relay.log.
"""
from __future__ import annotations

import email.utils
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.parser import Parser
from pathlib import Path

API = os.environ.get("FOREMAND_API", "https://foremand.com/api/v1")
HOME = Path.home() / ".foremand"
HEARTBEAT = 120  # seconds; the server ends a relay after 600 with none.
WAIT = 30  # long-poll seconds
NOTE_EVERY = 3600  # one "no mailbox" note per sender and session an hour
NOTE_MARK = "[relay note]"
SESSION = re.compile(r"[a-z0-9-]{1,64}")


def log(text: str) -> None:
    with open(HOME / "relay.log", "a") as f:
        f.write(time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + text + "\n")


def call(token: str, method: str, path: str, body: dict | None = None,
         timeout: float = 10) -> tuple[int, dict]:
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def mailbox(dirmail: Path, session: str) -> Path | None:
    """DIRMAIL/SESSION when it is a real Maildir: a valid name, no symlink
    anywhere in it (D-0109, sol). None otherwise."""
    session = session.lower()
    if not SESSION.fullmatch(session):
        return None
    box = dirmail / session
    parts = [box] + [box / sub for sub in ("tmp", "new", "cur")]
    if any(p.is_symlink() or not p.is_dir() for p in parts):
        return None
    return box


def native(box: Path, text: str) -> bool:
    """Native messaging first (H 2026-12-12): a Codex session named in
    native.json gets the mail in its own queue. False: use DirMail."""
    try:
        cfg = json.loads((box / "native.json").read_text())
    except (OSError, ValueError):
        return False
    thread = cfg.get("codex_thread") if isinstance(cfg, dict) else None
    if not isinstance(thread, str) or not thread:
        return False
    try:
        return subprocess.run(["codex", "queue", "--thread", thread, "--message", text],
                              capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def deliver(dirmail: Path, m: dict, to: str = "") -> bool:
    """Hand one ForeMail message to its session: native, else DIRMAIL/<for>/new.
    True when it is there; False when the session has no mailbox."""
    box = mailbox(dirmail, str(m["for"]))
    if box is None:
        return False
    name = f"foremail-{m['id']}.{socket.gethostname().split('.')[0]}"
    if (box / "new" / name).exists() or any(p.name.startswith(name) for p in (box / "cur").iterdir()):
        return True  # delivered before a crash: do not write it twice
    head = [f"From: {m.get('from') or ''}", f"To: {to or m['for']}",
            f"Date: {email.utils.formatdate(usegmt=True)}",
            f"Message-ID: <foremail-{m['id']}@foremand.com>",
            f"Subject: {(m.get('subject') or '').splitlines()[0] if m.get('subject') else ''}",
            f"X-Foremand-Trusted: {'yes' if m.get('trusted') else 'no'}"]
    if m.get("from_person"):
        head.append("X-Foremand-From-Person: yes")
    text = "\n".join(head) + "\n\n" + str(m.get("body") or "") + "\n"
    if native(box, text):
        return True
    tmp = box / "tmp" / name
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.link(tmp, box / "new" / name)
    tmp.unlink()
    return True


def note(dirmail: Path, sender: str, subject: str, text: str) -> None:
    """A DirMail note from the relay to the session that filed the mail."""
    box = mailbox(dirmail, sender) if sender else None
    if box is None:
        return
    name = f"relay-{time.time_ns()}.{os.getpid()}"
    tmp = box / "tmp" / name
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (f"From: relay\nTo: {sender}\nDate: {email.utils.formatdate(usegmt=True)}\n"
                      f"Subject: {subject}\n\n{text}\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.link(tmp, box / "new" / name)
    tmp.unlink()


def send_out(token: str, me: str, own_box: Path, relay: str = "", user: str = "") -> None:
    """Send what sessions filed in the relay's own mailbox, To: a ForeMail address.
    Mail to a session on this relay stays on this machine."""
    new = own_box / "new"
    if not new.is_dir():
        return
    dirmail = own_box.parent
    for f in sorted(new.iterdir()):
        msg = Parser().parsestr(f.read_text(errors="replace"))
        to = (msg.get("To") or "").strip()
        parts = to.split("@")
        if len(parts) not in (3, 4) or parts[-1].lower() != "foremand.com":
            continue  # not outbound ForeMail: mail for the relay's owner, leave it
        sender = (msg.get("From") or "").strip() or "?"
        back = f"{sender}@{relay}@{user}@foremand.com" if relay and user else sender
        if (len(parts) == 4 and relay and user and parts[1].lower() == relay.lower()
                and parts[2].lower() == user.lower()):
            local = {"id": f"local-{f.name}", "for": parts[0], "from": back,
                     "subject": msg.get("Subject") or "", "body": msg.get_payload(), "trusted": True}
            if deliver(dirmail, local, to):
                os.replace(f, own_box / "cur" / (f.name + ":2,S"))
                log(f"local {sender} -> {parts[0]}")
            else:
                os.replace(f, own_box / "cur" / (f.name + ":2,F"))
                note(dirmail, sender, f"not sent: mail to {to}",
                     f"There is no mailbox {parts[0].lower()} on this relay.")
            continue
        body = {"to": to, "subject": msg.get("Subject") or None,
                "body": f"From {back} via relay.\n\n{msg.get_payload()}"}
        status, out = call(token, "POST", f"/inbox/{urllib.parse.quote(me)}/messages", body)
        link = (out.get("approval") or {}).get("approve_url") or out.get("approve_url")
        if link:  # 202: held until the person approves; 403: needs approval first
            again = " After they approve it, file the same message again." if status == 403 else ""
            note(dirmail, sender, f"approval needed: mail to {to}",
                 f"Your mail to {to} waits for the person. Give them this link: {link}.{again}")
        if out.get("moved_to"):
            note(dirmail, sender, f"moved: {to}",
                 f"{to} moved to its own inbox. Write to {out['moved_to']} from now on.")
        if status in (201, 202):
            os.replace(f, own_box / "cur" / (f.name + ":2,S"))
            log(f"out {sender} -> {to}: {status}")
        elif status in (429, 500, 502, 503):
            return  # try again later
        else:
            os.replace(f, own_box / "cur" / (f.name + ":2,F"))  # F: failed, kept for the agent
            log(f"out {sender} -> {to}: {status} {out.get('error', '')}")
            if not link:
                note(dirmail, sender, f"not sent: mail to {to}",
                     f"The relay could not send your mail to {to}: {out.get('error') or status}")


class Relay:
    """One relay: the loop calls step() until it returns False."""

    def __init__(self, login: Path, dirmail: Path, wait: int = WAIT):
        self.token = (login / "token").read_text().strip()
        self.me = (login / "inbox").read_text().strip()
        self.own = login.name
        self.dirmail = dirmail
        self.wait = wait
        self.own_box = dirmail / self.own.lower()
        for sub in ("tmp", "new", "cur"):
            (self.own_box / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
        self.relay = ""  # this relay's inbox name, from the heartbeat
        self.user = ""
        self.noted: dict[tuple[str, str], float] = {}
        self.beat = 0.0
        self.since = 0  # the last message id handled; mail for the relay itself is skipped once
        self.q = urllib.parse.quote(self.me)

    def heartbeat(self) -> bool:
        status, out = call(self.token, "POST", "/relay/heartbeat")
        if status == 401:
            log("token dead: relay stops")
            return False
        self.beat = time.time()
        parts = (out.get("relay") or "").split("@")
        if len(parts) == 3:
            self.relay, self.user = parts[0], parts[1]
        return True

    def missing(self, m: dict) -> None:
        """No mailbox for this session: the mail goes to the Foremand, marked
        undelivered, and the sender gets one note an hour, never to a note."""
        call(self.token, "POST", f"/relay/undeliverable/{m['id']}")
        sender, session = str(m.get("from") or ""), str(m["for"]).lower()
        if not sender or str(m.get("subject") or "").startswith(NOTE_MARK):
            return
        key = (sender.lower(), session)
        if time.time() - self.noted.get(key, 0) < NOTE_EVERY:
            return
        self.noted[key] = time.time()
        call(self.token, "POST", f"/inbox/{self.q}/messages", {
            "to": sender, "subject": f"{NOTE_MARK} no mailbox {session}",
            "body": f"There is no mailbox {session} on {self.relay or 'this relay'}. "
                    "The person's Foremand has your mail."})

    def step(self) -> bool:
        if time.time() - self.beat >= HEARTBEAT and not self.heartbeat():
            return False
        send_out(self.token, self.me, self.own_box, self.relay, self.user)
        status, got = call(self.token, "GET", f"/inbox/{self.q}/messages?unread=1&since="
                           f"{self.since}&limit=50&wait={self.wait}", timeout=self.wait + 10)
        if status != 200:
            time.sleep(10 if self.wait else 0)
            return True
        for m in got.get("messages") or []:
            if m.get("for"):
                to = (f"{m['for']}@{self.relay}@{self.user}@foremand.com"
                      if self.relay and self.user else "")
                try:
                    there = deliver(self.dirmail, m, to)
                except OSError as e:
                    log(f"deliver #{m.get('id')}: {e}")
                    break  # keep since here: the next step tries this one again
                if there:
                    call(self.token, "POST", f"/inbox/{self.q}/messages/{m['id']}/read")
                else:
                    self.missing(m)
            self.since = max(self.since, int(m["id"]))
        return True


def main() -> None:
    cfg = json.loads((HOME / "relay.json").read_text())
    login, dirmail = Path(cfg["login"]).expanduser(), Path(cfg["dirmail"]).expanduser()
    dirmail.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(dirmail / ".relay.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return  # another relay runs on this machine
    relay = Relay(login, dirmail)
    log(f"relay {relay.own} up")
    while relay.step():
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # noqa: BLE001  never print the token
        log(f"relay stopped: {type(err).__name__}")
        sys.exit(0)
