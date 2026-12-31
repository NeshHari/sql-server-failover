"""Watches the lab from the host while something breaks. Prints one JSON line per attempt.

A client writes orders through the shared address, the way an application would. Beside it, a watcher
for each server asks that server directly, over the management network, whether it is the primary, and
if so tries to write to it. It can still ask a server that the others have lost sight of.

All times come from this one computer's clock, so they can be compared.
"""

import argparse
import http.server
import json
import logging
import os
import pathlib
import signal
import socket
import sys
import threading
import time

import pytds

STOP = threading.Event()
logging.getLogger("pytds").setLevel(logging.ERROR)  # it warns when a login is a few milliseconds late
NAME = "orders.lab.test"  # the name in the servers' certificate
ROLE = "select role_desc from sys.dm_hadr_availability_replica_states where is_local = 1"
SYNC = """select count(*) from sys.dm_hadr_database_replica_states
  where synchronization_state_desc = 'SYNCHRONIZED' and is_suspended = 0"""
# What one server knows about each copy. The primary knows about all three, the others about their own.
COPIES = """select r.replica_server_name, s.role_desc, s.connected_state_desc, s.last_connect_error_description,
    d.synchronization_state_desc, d.database_state_desc, d.is_suspended, d.suspend_reason_desc,
    d.last_received_lsn, d.last_hardened_lsn, d.last_redone_lsn, d.last_commit_lsn, d.recovery_lsn, d.log_send_queue_size, d.redo_queue_size
  from sys.dm_hadr_availability_replica_states s join sys.availability_replicas r on r.replica_id = s.replica_id
    left join sys.dm_hadr_database_replica_states d on d.replica_id = s.replica_id"""


class Server:
    """One address, with a connection that is opened again whenever it breaks."""

    def __init__(self, address, login, password, database):
        self.address, self.login, self.password, self.database = address, login, password, database
        self.connection = None

    def run(self, statement, values=(), rows=False):
        try:
            if self.connection is None:
                plain = socket.create_connection((self.address, 1433), timeout=2)
                # Checks the certificate against the lab's own authority.
                self.connection = pytds.connect(
                    NAME, sock=plain, database=self.database, user=self.login, password=self.password,
                    cafile=str(STATE / "ca.crt"), login_timeout=3, timeout=3, autocommit=True,
                )
            with self.connection.cursor() as cursor:
                cursor.execute(statement, values)
                return cursor.fetchall() if rows else None
        except Exception:
            broken, self.connection = self.connection, None
            try:
                broken.close()
            except Exception:
                pass
            raise


def secret(name):
    return (STATE / "secrets" / name).read_text().strip()


def server_address(number):
    return f"{os.environ.get('MANAGEMENT_NET', '192.168.151')}.1{number}"


def log(started, who, what, **more):
    # One write per line, because several threads share the output.
    sys.stdout.write(json.dumps({"from": started, "to": time.time(), "who": who, "what": what, **more}) + "\n")
    sys.stdout.flush()


def write(server, who, number):
    order, started = f"{who}-{os.getpid()}-{number}", time.time()
    try:
        server.run("insert into placed (id) values (%s)", (order,))
        log(started, who, "saved", order=order)
        return True
    except Exception as error:
        # It may or may not have been saved. Either way nobody was told that it was.
        log(started, who, "failed", order=order, why=str(error)[:120])
        return False


def client():
    server = Server(SHARED_IP, "client", secret("writer"), "orders")
    number = 0
    while not STOP.is_set():
        number += 1
        write(server, "client", number)
        time.sleep(0.1)


def watcher(name, address):
    role = Server(address, "observer", secret("reader"), "master")
    direct = Server(address, "client", secret("writer"), "orders")
    number = 0
    while not STOP.is_set():
        started = time.time()
        try:
            found = role.run(ROLE, rows=True)
            log(started, name, "role", role=found[0][0] if found else "NONE")
            if found and found[0][0] == "PRIMARY":
                number += 1
                write(direct, name, number)
        except Exception as error:
            log(started, name, "role", role="NO ANSWER", why=str(error)[:120])
        time.sleep(0.2)


class Alerts(http.server.BaseHTTPRequestHandler):
    """Alertmanager sends its messages here, as it would to a chat or a pager."""

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for alert in message["alerts"]:
            log(time.time(), "alerts", alert["status"], alert=alert["labels"]["alertname"], server=alert["labels"].get("server"))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_):
        pass


def check():
    """Exactly one primary, and three copies that have everything."""
    primaries, in_sync = [], 0
    for number in (1, 2, 3):
        server = Server(server_address(number), "observer", secret("reader"), "master")
        if server.run(ROLE, rows=True)[0][0] == "PRIMARY":
            primaries.append(f"sql{number}")
            in_sync = server.run(SYNC, rows=True)[0][0]
    print(*primaries, f"{in_sync} copies in sync")
    client_works = Server(SHARED_IP, "client", secret("writer"), "orders").run("select 1", rows=True)
    sys.exit(not (len(primaries) == 1 and in_sync == 3 and client_works))


def report():
    """What every server says about the copies, for finding out what went wrong."""
    for number in (1, 2, 3):
        try:
            server = Server(server_address(number), "observer", secret("reader"), "master")
            print(f"sql{number}:", *server.run("select name, state_desc from sys.databases where database_id > 4", rows=True))
            print(*server.run(COPIES, rows=True), sep="\n")
        except Exception as error:
            print(f"sql{number}: {error!r}")


def orders():
    """Every order that the database has now."""
    rows = Server(SHARED_IP, "client", secret("writer"), "orders").run("select id from placed", rows=True)
    print(*(row[0] for row in rows), sep="\n")


def main():
    if options.report:
        report()
        return
    if options.check:
        check()
    if options.orders:
        orders()
        return
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    alerts = http.server.ThreadingHTTPServer(("127.0.0.1", 9095), Alerts)
    threading.Thread(target=alerts.serve_forever, daemon=True).start()
    threads = [threading.Thread(target=client)]
    threads += [threading.Thread(target=watcher, args=(f"sql{n}", server_address(n))) for n in (1, 2, 3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


parser = argparse.ArgumentParser()
parser.add_argument("--state", type=pathlib.Path, required=True)
parser.add_argument("--check", action="store_true")
parser.add_argument("--report", action="store_true")
parser.add_argument("--orders", action="store_true")
options = parser.parse_args()
STATE = options.state
SHARED_IP = os.environ.get("SHARED_IP", "192.168.150.100")
main()
