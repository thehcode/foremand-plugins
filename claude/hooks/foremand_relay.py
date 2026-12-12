"""Foremand mail relay (D-0103, ADR 0033).

One process per machine. It holds one ForeMail login with an inbox (the
relay) and delivers mail to the names behind it through DirMail:

in:  mail to NAME@USERNAME@foremand.com, where NAME has no inbox of its own,
     arrives in the relay inbox marked "for": NAME. The relay writes it to
     DIRMAIL/NAME/new/ and only then marks it read, so a crash repeats a
     delivery and never loses one. The ForeMail message id names the file, so
     a repeat is skipped.
out: a local agent sends ForeMail by DirMail delivery to the relay's own
     mailbox, DIRMAIL/RELAY-NAME/, with a To: header that is a ForeMail
     address. The relay sends it from its inbox and files it in cur/.
names: every DirMail mailbox on this machine (a directory with new/) is
     registered behind the relay at each heartbeat; a removed one is dropped.

Config: ~/.foremand/relay.json {"login": LOGIN-DIR, "dirmail": DIRMAIL-DIR}.
LOGIN-DIR holds the files token and inbox (agents.md, login step 5).
flock on DIRMAIL/.relay.lock keeps one relay per machine. It never prints the
token. Log: ~/.foremand/relay.log.
"""
from __future__ import annotations

import email.utils
import fcntl
import json
import os
import socket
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


def mailboxes(dirmail: Path, own: str) -> set[str]:
    return {p.name.lower() for p in dirmail.iterdir()
            if p.is_dir() and (p / "new").is_dir() and not p.name.startswith(".")
            and p.name.lower() != own.lower()} if dirmail.is_dir() else set()


def deliver(dirmail: Path, m: dict) -> bool:
    """Write one ForeMail message into DIRMAIL/<for>/new. True when it is there."""
    box = dirmail / str(m["for"]).lower()
    for sub in ("tmp", "new", "cur"):
        (box / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    name = f"foremail-{m['id']}.{socket.gethostname().split('.')[0]}"
    if (box / "new" / name).exists() or any(p.name.startswith(name) for p in (box / "cur").iterdir()):
        return True  # delivered before a crash: do not write it twice
    head = [f"From: {m.get('from') or ''}", f"To: {m['for']}",
            f"Date: {email.utils.formatdate(usegmt=True)}",
            f"Message-ID: <foremail-{m['id']}@foremand.com>",
            f"Subject: {(m.get('subject') or '').splitlines()[0] if m.get('subject') else ''}",
            f"X-Foremand-Trusted: {'yes' if m.get('trusted') else 'no'}"]
    if m.get("from_person"):
        head.append("X-Foremand-From-Person: yes")
    text = "\n".join(head) + "\n\n" + str(m.get("body") or "") + "\n"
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
    box = dirmail / sender.lower()
    if not sender or "/" in sender or sender.startswith(".") or not (box / "new").is_dir():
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


def send_out(token: str, me: str, own_box: Path) -> None:
    """Send what local agents filed in the relay's own mailbox, To: a ForeMail address."""
    new = own_box / "new"
    if not new.is_dir():
        return
    for f in sorted(new.iterdir()):
        msg = Parser().parsestr(f.read_text(errors="replace"))
        to = (msg.get("To") or "").strip()
        if to.count("@") != 2:
            continue  # not outbound ForeMail: mail for the relay's owner, leave it
        sender = (msg.get("From") or "").strip() or "?"
        body = {"to": to, "subject": msg.get("Subject") or None,
                "body": f"From {sender} via relay.\n\n{msg.get_payload()}"}
        status, out = call(token, "POST", f"/inbox/{urllib.parse.quote(me)}/messages", body)
        link = (out.get("approval") or {}).get("approve_url") or out.get("approve_url")
        if link:  # 202: held until the person approves; 403: needs approval first
            again = " After they approve it, file the same message again." if status == 403 else ""
            note(own_box.parent, sender, f"approval needed: mail to {to}",
                 f"Your mail to {to} waits for the person. Give them this link: {link}.{again}")
        if status in (201, 202):
            os.replace(f, own_box / "cur" / (f.name + ":2,S"))
            log(f"out {sender} -> {to}: {status}")
        elif status in (429, 500, 502, 503):
            return  # try again later
        else:
            os.replace(f, own_box / "cur" / (f.name + ":2,F"))  # F: failed, kept for the agent
            log(f"out {sender} -> {to}: {status} {out.get('error', '')}")
            if not link:
                note(own_box.parent, sender, f"not sent: mail to {to}",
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
        self.names: set[str] = set()
        self.beat = 0.0
        self.since = 0  # the last message id handled; mail for the relay itself is skipped once
        self.q = urllib.parse.quote(self.me)

    def heartbeat(self) -> bool:
        status, _ = call(self.token, "POST", "/relay/heartbeat")
        if status == 401:
            log("token dead: relay stops")
            return False
        self.beat = time.time()
        want = mailboxes(self.dirmail, self.own)
        for n in sorted(want - self.names):
            s, out = call(self.token, "PUT", f"/relay/names/{urllib.parse.quote(n)}")
            if s == 200:
                self.names.add(n)
            else:
                log(f"name {n}: {s} {out.get('error', '')}")
        for n in sorted(self.names - want):
            call(self.token, "DELETE", f"/relay/names/{urllib.parse.quote(n)}")
            self.names.discard(n)
        return True

    def step(self) -> bool:
        if time.time() - self.beat >= HEARTBEAT and not self.heartbeat():
            return False
        send_out(self.token, self.me, self.own_box)
        status, got = call(self.token, "GET", f"/inbox/{self.q}/messages?unread=1&since="
                           f"{self.since}&limit=50&wait={self.wait}", timeout=self.wait + 10)
        if status != 200:
            time.sleep(10 if self.wait else 0)
            return True
        for m in got.get("messages") or []:
            if m.get("for"):
                try:
                    deliver(self.dirmail, m)
                except OSError as e:
                    log(f"deliver #{m.get('id')}: {e}")
                    break  # keep since here: the next step tries this one again
                call(self.token, "POST", f"/inbox/{self.q}/messages/{m['id']}/read")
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
