"""Isolated HTTP service processes and clients for the integration scenarios."""

import csv
import io
import json
import multiprocessing
import os
import re
import sqlite3
import socket
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.cookiejar import CookieJar
from importlib import import_module
from pathlib import Path
from queue import Empty
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener
from uuid import uuid4

import cv2
import numpy as np
import pymupdf


MODULES = {
    "user": "user_service.us_app", "admin": "admin_service.as_app",
    "printing": "printing_service.ps_app", "correction": "correction_service.cs_app",
    "exam_presence": "exam_presence_service.ep_app", "grades": "grades_service.grades_app",
    "log": "log_service.log_app", "proxy": "proxy_service.proxy_app",
}
PASSWORD = "t01-test-password"
COURSE = "Matemática A"
MARKER = pymupdf.Rect(200, 200, 240, 240)


def run_service(name, port, environment, clock, ready, stop):
    """Use the real service, with only the exam clock controlled by the test."""
    from werkzeug.serving import WSGIRequestHandler, make_server

    class QuietHandler(WSGIRequestHandler):
        def log_request(self, *args, **kwargs):
            pass

    for setting in ("ADMIN_PROXY_SECRET", "CORRECTION_PROXY_SECRET", "EXAM_PRESENCE_PROXY_SECRET",
                    "GRADES_PROXY_SECRET", "USER_PROXY_SECRET", "GRADES_CORRECTION_SECRET", "LOG_SERVICE_SECRET"):
        os.environ.pop(setting, None)
    tempfile.tempdir = str(Path(environment["LOG_TEXT_FILE"]).parent)
    os.environ.update(environment)
    module = import_module(MODULES[name])
    if name == "admin":
        module.exam_now = lambda: datetime.fromtimestamp(clock.value, module.EXAM_TIME_ZONE).replace(tzinfo=None)
    elif name == "correction":
        cv2.setNumThreads(1)
        module.current_utc_time = lambda: datetime.fromtimestamp(clock.value, timezone.utc).replace(tzinfo=None)
    elif name == "exam_presence":
        class ExamClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(clock.value, tz)

        module.datetime = ExamClock
    app = module.create_app() if name == "printing" else module.app
    server = make_server("127.0.0.1", port, app, threaded=True, request_handler=QuietHandler)
    server.timeout = 0.2
    ready.put(name)
    try:
        while not stop.is_set():
            server.handle_request()
    finally:
        server.server_close()


def service_ports():
    with_sockets = []
    try:
        for name in MODULES:
            listener = socket.socket()
            with_sockets.append((name, listener))
            listener.bind(("127.0.0.1", 0))
        return {name: listener.getsockname()[1] for name, listener in with_sockets}
    finally:
        for _, listener in with_sockets:
            listener.close()


def upload_body(fields, filename, contents, content_type):
    boundary = uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                 f'Content-Type: {content_type}\r\n\r\n'.encode())
    parts.extend((contents, f'\r\n--{boundary}--\r\n'.encode()))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


class Browser:
    """HTTP client with one cookie jar per user and ordinary redirect handling."""

    def __init__(self, base):
        self.base = base
        self.opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    def request(self, path, *, form=None, payload=None, upload=None, status=200, final_path=None,
                method=None, headers=None):
        data, headers = None, dict(headers or {})
        if upload is not None:
            data, content_type = upload_body(form or {}, *upload)
            headers["Content-Type"] = content_type
        elif form is not None:
            data = urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=150)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            actual_path = urlsplit(response.geturl()).path
            if (response.status != status or (final_path is not None and actual_path != final_path)
                    or urlsplit(response.geturl()).netloc != urlsplit(self.base).netloc):
                detail = re.sub(r"\s+", " ", body.decode("utf-8", errors="replace"))[:1600]
                raise AssertionError(f"{request.get_method()} {path}: HTTP {response.status}, {actual_path}; {detail}")
            return body

    def text(self, path, **kwargs):
        return self.request(path, **kwargs).decode("utf-8")

    def login(self, user_id, home="/"):
        self.text("/", final_path="/login")
        self.text("/login", form={"user_id": user_id, "password": PASSWORD}, final_path=home)
        return self


def read_db(root, service, sql, parameters=()):
    database = root / f"{service}.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(sql, parameters)]


def decode_corner(page):
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(3, 3), clip=pymupdf.Rect(0, 0, 110, 110),
                             colorspace=pymupdf.csGRAY)
    pixels = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)
    return cv2.QRCodeDetector().detectAndDecode(pixels)[0]


def rasterize_sheet(document, start, color):
    with pymupdf.open() as scan:
        # Scan the cover and four answers, in a different order than printing.
        for offset in (0, 3, 1, 4, 2):
            source = document[start + offset]
            if offset:
                source.draw_rect(MARKER, color=color, fill=color)
            raster = source.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
            page = scan.new_page(width=source.rect.width, height=source.rect.height)
            page.insert_image(page.rect, pixmap=raster)
        return scan.tobytes(deflate=True)


class ServiceIntegrationTestCase(unittest.TestCase):
    def start_services(self, *, automatic_secrets=False):
        self.addCleanup(cv2.setNumThreads, cv2.getNumThreads())
        cv2.setNumThreads(1)
        self.context = multiprocessing.get_context("spawn")
        self.clock = self.context.Value("d", datetime(2030, 1, 15, 8, tzinfo=timezone.utc).timestamp())
        self.ready = self.context.Queue()
        self.addCleanup(self.ready.close)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ports = service_ports()
        self.urls = {name: f"http://127.0.0.1:{port}" for name, port in self.ports.items()}
        environment = {f"{name.upper()}_DATABASE_URL": f"sqlite:///{(self.root / (name + '.sqlite')).as_posix()}"
                       for name in MODULES}
        for name in ("user", "admin", "correction", "exam_presence", "grades"):
            environment[f"PROXY_{name.upper()}_SERVICE_URL"] = self.urls[name]
            environment[f"{name.upper()}_PROXY_SECRET"] = uuid4().hex
        environment.update({
            "ADMIN_PROXY_URL": self.urls["proxy"], "ADMIN_PRINTING_RPC_URL": self.urls["printing"],
            "ADMIN_EXAM_PRESENCE_URL": self.urls["exam_presence"], "ADMIN_CORRECTION_URL": self.urls["correction"],
            "ADMIN_GRADES_URL": self.urls["grades"], "CORRECTION_ADMIN_URL": self.urls["admin"],
            "CORRECTION_PROXY_URL": self.urls["proxy"], "CORRECTION_GRADES_URL": self.urls["grades"],
            "CORRECTION_EXAM_PRESENCE_URL": self.urls["exam_presence"], "EXAM_PRESENCE_PROXY_URL": self.urls["proxy"],
            "EXAM_PRESENCE_ADMIN_URL": self.urls["admin"], "GRADES_ADMIN_URL": self.urls["admin"],
            "GRADES_EXAM_PRESENCE_URL": self.urls["exam_presence"], "GRADES_CORRECTION_URL": self.urls["correction"],
            "GRADES_CORRECTION_SECRET": uuid4().hex, "LOG_SERVICE_URL": self.urls["log"],
            "LOG_SERVICE_SECRET": uuid4().hex, "LOG_TEXT_FILE": str(self.root / "events.log"),
            "PRINTING_OUTPUT_DIR": str(self.root / "printing-output"), "PROXY_SESSION_TTL_SECONDS": "3600",
            "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1",
        })
        if automatic_secrets:
            environment = {key: value for key, value in environment.items() if not key.endswith("_SECRET")}
        self.environment = environment
        self.processes = {}
        self.addCleanup(self.shutdown_services)
        for name in self.ports:
            self.spawn_service(name)
        self.wait_for_services(set(self.ports))
        return self.clock

    def spawn_service(self, name):
        self.assertNotIn(name, self.processes)
        stop = self.context.Event()
        process = self.context.Process(target=run_service, args=(
            name, self.ports[name], self.environment, self.clock, self.ready, stop,
        ))
        process.start()
        self.processes[name] = (process, stop)

    def wait_for_services(self, names):
        running = set()
        try:
            for _ in names:
                running.add(self.ready.get(timeout=40))
        except Empty:
            self.fail(f"Services failed to start: {names - running}")
        self.assertEqual(running, names)

    def stop_service(self, name):
        process, stop = self.processes[name]
        stop.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(5)
        process.close()
        del self.processes[name]

    def shutdown_services(self):
        for _, stop in self.processes.values():
            stop.set()
        for name in list(self.processes):
            self.stop_service(name)

    def register_users(self, label):
        users_csv = io.StringIO()
        writer = csv.writer(users_csv)
        writer.writerow(("name", "password", "role", "courses", "civil_id"))
        writer.writerows([
            (f"Admin {label}", PASSWORD, "Administrator", "", ""),
            (f"Vigilante {label}", PASSWORD, "Exam invigilator", "", ""),
            (f"Ana {label}", PASSWORD, "Student", COURSE, "01000001"),
            (f"Bruno {label}", PASSWORD, "Student", COURSE, "01000002"),
            *((f"Professor {number} {label}", PASSWORD, "Professor", COURSE, "") for number in range(1, 6)),
        ])
        Browser(self.urls["user"]).text("/users/bulk-add", upload=("users.csv", users_csv.getvalue().encode(), "text/csv"),
                                        final_path="/list_users/sucess")
        users = {row["name"]: row["id"] for row in read_db(self.root, "user", "SELECT id, name FROM users")}
        self.assertEqual(len(users), 9)
        course = read_db(self.root, "user", "SELECT id FROM courses WHERE name = ?", (COURSE,))[0]["id"]
        return users, course

