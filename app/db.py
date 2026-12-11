import ipaddress
import logging
import os
import re
import socket
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
for env_file in (BASE_DIR / '.env', BASE_DIR / 'env'):
    if env_file.is_file():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                name, value = line.split('=', 1)
                os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))

DATABASE_URL = os.getenv('DATABASE_URL')
if not DATABASE_URL:
    raise RuntimeError('DATABASE_URL is not set. Configure the PostgreSQL connection string before starting the API.')
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = 'postgresql://' + DATABASE_URL[len('postgres://'):]
IntegrityError = psycopg.IntegrityError

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS students (
        id SERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
        department TEXT NOT NULL, semester INTEGER NOT NULL CHECK(semester BETWEEN 1 AND 8),
        phone TEXT, attendance DOUBLE PRECISION NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS faculty (
        id SERIAL PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE NOT NULL,
        department TEXT NOT NULL, phone TEXT, faculty_code_hash TEXT, password_hash TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS academic_records (
        id SERIAL PRIMARY KEY, student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        subject TEXT NOT NULL, semester INTEGER NOT NULL, internal_marks DOUBLE PRECISION NOT NULL DEFAULT 0,
        test_marks DOUBLE PRECISION NOT NULL DEFAULT 0, previous_semester_marks DOUBLE PRECISION NOT NULL DEFAULT 0,
        percentile_12th DOUBLE PRECISION NOT NULL DEFAULT 0, UNIQUE(student_id, subject, semester))""",
    """CREATE TABLE IF NOT EXISTS attendance (
        id SERIAL PRIMARY KEY, student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        subject TEXT NOT NULL, classes_held INTEGER NOT NULL, classes_attended INTEGER NOT NULL, date TEXT,
        UNIQUE(student_id, subject, date))""",
    """CREATE TABLE IF NOT EXISTS assignments (
        id SERIAL PRIMARY KEY, student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        subject TEXT NOT NULL, title TEXT NOT NULL, due_date TEXT, status TEXT NOT NULL DEFAULT 'pending',
        score DOUBLE PRECISION, submission_file_name TEXT, submission_file_path TEXT,
        submission_content_type TEXT, submission_file_size INTEGER, submitted_at TIMESTAMPTZ,
        definition_file_name TEXT, definition_file_path TEXT, definition_content_type TEXT,
        definition_file_size INTEGER,
        UNIQUE(student_id, subject, title))""",
    """CREATE TABLE IF NOT EXISTS tests (
        id SERIAL PRIMARY KEY, faculty_id INTEGER REFERENCES faculty(id), subject TEXT NOT NULL,
        title TEXT NOT NULL, total_marks DOUBLE PRECISION NOT NULL, scheduled_at TEXT, question_paper TEXT,
        question_paper_file_name TEXT, question_paper_file_path TEXT, question_paper_content_type TEXT,
        question_paper_file_size INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS submissions (
        id SERIAL PRIMARY KEY, test_id INTEGER NOT NULL REFERENCES tests(id) ON DELETE CASCADE,
        student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE, answer_paper TEXT NOT NULL,
        file_name TEXT, file_path TEXT, content_type TEXT, file_size INTEGER,
        annotations_json TEXT NOT NULL DEFAULT '[]', manual_marks_json TEXT NOT NULL DEFAULT '[]', submitted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        score DOUBLE PRECISION, feedback TEXT, review_mode TEXT NOT NULL DEFAULT 'manual', status TEXT NOT NULL DEFAULT 'submitted',
        UNIQUE(test_id, student_id))""",
    """CREATE TABLE IF NOT EXISTS auth_sessions (
        token TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('admin', 'faculty', 'student')),
        account_id INTEGER NOT NULL, email TEXT NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS results (
        id SERIAL PRIMARY KEY, student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        subject TEXT NOT NULL, semester INTEGER NOT NULL, marks DOUBLE PRECISION NOT NULL,
        total_marks DOUBLE PRECISION NOT NULL DEFAULT 100, grade TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 1,
        published_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS stored_files (
        storage_key TEXT PRIMARY KEY,
        file_name TEXT,
        content_type TEXT NOT NULL,
        file_size INTEGER NOT NULL,
        data BYTEA NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
)


def _postgres_sql(sql: str) -> str:
    return re.sub(r'\?', '%s', sql)


_THREAD_LOCAL = threading.local()
_CONN_LOCK = threading.Lock()
_OPEN_CONNECTIONS: set[psycopg.Connection] = set()


def _resolve_ipv4_hostaddr(params: dict[str, str]) -> str | None:
    if params.get('hostaddr'):
        return None
    host = (params.get('host') or '').strip()
    if not host or host.startswith('/') or ',' in host:
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    port = int(params.get('port') or 5432)
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
        if not infos:
            raise OSError('No IPv4 A records returned')
        hostaddr = infos[0][4][0]
        logger.debug('Resolved PostgreSQL host=%s port=%s to IPv4 hostaddr=%s', host, port, hostaddr)
        return hostaddr
    except (socket.gaierror, OSError) as exc:
        logger.error('IPv4 DNS resolution failed for PostgreSQL host=%s port=%s: %s', host, port, exc)
        raise psycopg.OperationalError(f"IPv4 DNS resolution failed for database host '{host}': {exc}") from exc


def _open_connection() -> psycopg.Connection:
    try:
        params = conninfo_to_dict(DATABASE_URL)
    except psycopg.ProgrammingError as exc:
        logger.error('Invalid PostgreSQL connection string configuration: %s', exc)
        raise
    hostaddr = _resolve_ipv4_hostaddr(params)
    connect_kwargs: dict[str, Any] = {
        'row_factory': dict_row,
        'autocommit': True,
    }
    if hostaddr:
        connect_kwargs['hostaddr'] = hostaddr
    try:
        conn = psycopg.connect(DATABASE_URL, **connect_kwargs)
        with _CONN_LOCK:
            _OPEN_CONNECTIONS.add(conn)
        return conn
    except psycopg.Error as exc:
        logger.error(
            'PostgreSQL connection failed (host=%s, hostaddr=%s, port=%s, dbname=%s, sslmode=%s, channel_binding=%s): %s',
            params.get('host') or '<default>',
            hostaddr or params.get('hostaddr') or '<none>',
            params.get('port') or '5432',
            params.get('dbname') or '<default>',
            params.get('sslmode') or '<default>',
            params.get('channel_binding') or '<default>',
            exc,
        )
        raise


def close_connection() -> None:
    conn = getattr(_THREAD_LOCAL, 'conn', None)
    _THREAD_LOCAL.conn = None
    if conn is not None:
        with _CONN_LOCK:
            _OPEN_CONNECTIONS.discard(conn)
        if not conn.closed:
            try:
                conn.close()
            except Exception as exc:
                logger.warning('Failed to close PostgreSQL connection cleanly: %s', exc)


def close_all_connections() -> None:
    _THREAD_LOCAL.conn = None
    with _CONN_LOCK:
        conns = list(_OPEN_CONNECTIONS)
        _OPEN_CONNECTIONS.clear()
    for conn in conns:
        if not conn.closed:
            try:
                conn.close()
            except Exception as exc:
                logger.warning('Failed to close PostgreSQL connection on shutdown: %s', exc)


@contextmanager
def connection():
    conn = getattr(_THREAD_LOCAL, 'conn', None)
    if conn is None or conn.closed:
        conn = _open_connection()
        _THREAD_LOCAL.conn = conn
    try:
        yield conn
    except (psycopg.OperationalError, psycopg.InterfaceError):
        close_connection()
        raise


def init_db():
    with connection() as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute('ALTER TABLE faculty ADD COLUMN IF NOT EXISTS faculty_code_hash TEXT')
        conn.execute('ALTER TABLE faculty ADD COLUMN IF NOT EXISTS password_hash TEXT')
        conn.execute('ALTER TABLE students ADD COLUMN IF NOT EXISTS password_hash TEXT')
        conn.execute('ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_name TEXT')
        conn.execute('ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_path TEXT')
        conn.execute('ALTER TABLE submissions ADD COLUMN IF NOT EXISTS content_type TEXT')
        conn.execute('ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_size INTEGER')
        conn.execute('ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_name TEXT')
        conn.execute('ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_path TEXT')
        conn.execute('ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_content_type TEXT')
        conn.execute('ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_size INTEGER')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_name TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_path TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_content_type TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_size INTEGER')
        conn.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS annotations_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS manual_marks_json TEXT NOT NULL DEFAULT '[]'")
        conn.execute("ALTER TABLE submissions ADD COLUMN IF NOT EXISTS review_mode TEXT NOT NULL DEFAULT 'manual'")
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_name TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_path TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_content_type TEXT')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_size INTEGER')
        conn.execute('ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ')


def query(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    pg_sql = _postgres_sql(sql)
    param_tuple = tuple(params)
    for attempt in range(2):
        try:
            with connection() as conn:
                return list(conn.execute(pg_sql, param_tuple).fetchall())
        except psycopg.OperationalError:
            if attempt == 1:
                raise
    return []


def execute(sql: str, params: Iterable[Any] = ()) -> dict[str, Any]:
    pg_sql = _postgres_sql(sql)
    param_tuple = tuple(params)
    upper = sql.lstrip().upper()
    returning_id = upper.startswith('INSERT') and 'AUTH_SESSIONS' not in sql.upper() and 'STORED_FILES' not in sql.upper()
    for attempt in range(2):
        try:
            with connection() as conn:
                if returning_id:
                    row = conn.execute(pg_sql + ' RETURNING id', param_tuple).fetchone()
                    return {'id': row['id'], 'affected': 1}
                cursor = conn.execute(pg_sql, param_tuple)
                return {'id': None, 'affected': cursor.rowcount}
        except psycopg.OperationalError:
            if attempt == 1:
                raise
    return {'id': None, 'affected': 0}
