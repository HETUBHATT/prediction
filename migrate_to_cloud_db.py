"""Copy local PostgreSQL data and uploaded files into a cloud PostgreSQL database (e.g., Neon or Render)."""

import argparse
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from app.db import DATABASE_URL as LOCAL_DATABASE_URL, SCHEMA

SERIAL_TABLES = (
    'students',
    'faculty',
    'academic_records',
    'attendance',
    'assignments',
    'tests',
    'submissions',
    'results',
)

TABLE_COLUMNS = {
    'students': ('id', 'name', 'email', 'department', 'semester', 'phone', 'attendance', 'password_hash', 'created_at'),
    'faculty': ('id', 'name', 'email', 'department', 'phone', 'faculty_code_hash', 'password_hash', 'created_at'),
    'academic_records': ('id', 'student_id', 'subject', 'semester', 'internal_marks', 'test_marks', 'previous_semester_marks', 'percentile_12th'),
    'attendance': ('id', 'student_id', 'subject', 'classes_held', 'classes_attended', 'date'),
    'assignments': (
        'id', 'student_id', 'subject', 'title', 'due_date', 'status', 'score',
        'submission_file_name', 'submission_file_path', 'submission_content_type', 'submission_file_size', 'submitted_at',
        'definition_file_name', 'definition_file_path', 'definition_content_type', 'definition_file_size',
    ),
    'tests': (
        'id', 'faculty_id', 'subject', 'title', 'total_marks', 'scheduled_at', 'question_paper',
        'question_paper_file_name', 'question_paper_file_path', 'question_paper_content_type', 'question_paper_file_size',
        'created_at',
    ),
    'submissions': (
        'id', 'test_id', 'student_id', 'answer_paper', 'file_name', 'file_path', 'content_type', 'file_size',
        'annotations_json', 'manual_marks_json', 'submitted_at', 'score', 'feedback', 'review_mode', 'status',
    ),
    'results': ('id', 'student_id', 'subject', 'semester', 'marks', 'total_marks', 'grade', 'published', 'published_at'),
}

ALTER_STATEMENTS = (
    'ALTER TABLE faculty ADD COLUMN IF NOT EXISTS faculty_code_hash TEXT',
    'ALTER TABLE faculty ADD COLUMN IF NOT EXISTS password_hash TEXT',
    'ALTER TABLE students ADD COLUMN IF NOT EXISTS password_hash TEXT',
    'ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_name TEXT',
    'ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_path TEXT',
    'ALTER TABLE submissions ADD COLUMN IF NOT EXISTS content_type TEXT',
    'ALTER TABLE submissions ADD COLUMN IF NOT EXISTS file_size INTEGER',
    'ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_name TEXT',
    'ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_path TEXT',
    'ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_content_type TEXT',
    'ALTER TABLE tests ADD COLUMN IF NOT EXISTS question_paper_file_size INTEGER',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_name TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_path TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_content_type TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS definition_file_size INTEGER',
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS annotations_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS manual_marks_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE submissions ADD COLUMN IF NOT EXISTS review_mode TEXT NOT NULL DEFAULT 'manual'",
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_name TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_path TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_content_type TEXT',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submission_file_size INTEGER',
    'ALTER TABLE assignments ADD COLUMN IF NOT EXISTS submitted_at TIMESTAMPTZ',
)


def normalize_url(url: str) -> str:
    return 'postgresql://' + url[len('postgres://'):] if url.startswith('postgres://') else url


def init_target(conn: psycopg.Connection) -> None:
    for stmt in SCHEMA:
        conn.execute(stmt)
    for stmt in ALTER_STATEMENTS:
        conn.execute(stmt)


def copy_table(source: psycopg.Connection, target: psycopg.Connection, table: str) -> int:
    cols = TABLE_COLUMNS[table]
    rows = source.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY id").fetchall()
    if not rows:
        return 0
    placeholders = ', '.join(['%s'] * len(cols))
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({placeholders}) ON CONFLICT (id) DO NOTHING"
    with target.cursor() as cur:
        for r in rows:
            cur.execute(sql, tuple(r[c] for c in cols))
    target.execute(
        f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 1), true)"
    )
    return len(rows)


def copy_stored_files(source: psycopg.Connection, target: psycopg.Connection) -> int:
    has_table = source.execute("SELECT to_regclass('public.stored_files') IS NOT NULL AS exists").fetchone()['exists']
    rows = (
        source.execute('SELECT storage_key, file_name, content_type, file_size, data FROM stored_files').fetchall()
        if has_table
        else []
    )
    seen = {r['storage_key'] for r in rows}
    upload_dir = Path(os.getenv('UPLOAD_DIR', 'data/submissions'))
    if upload_dir.is_dir():
        for f in upload_dir.iterdir():
            if f.is_file() and f.name not in seen:
                data = f.read_bytes()
                ext = f.suffix.lower()
                mime = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}.get(
                    ext, 'application/octet-stream'
                )
                rows.append({
                    'storage_key': f.name,
                    'file_name': f.name,
                    'content_type': mime,
                    'file_size': len(data),
                    'data': data,
                })
    if not rows:
        return 0
    sql = (
        'INSERT INTO stored_files(storage_key, file_name, content_type, file_size, data) '
        'VALUES (%s, %s, %s, %s, %s) ON CONFLICT (storage_key) DO NOTHING'
    )
    with target.cursor() as cur:
        for r in rows:
            cur.execute(
                sql,
                (r['storage_key'], r['file_name'], r['content_type'], r['file_size'], bytes(r['data'])),
            )
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description='Migrate local PostgreSQL data and uploads to a cloud PostgreSQL URL.')
    parser.add_argument('--source', default=LOCAL_DATABASE_URL, help='Source PostgreSQL URL (defaults to .env DATABASE_URL)')
    parser.add_argument('--target', default=os.getenv('TARGET_DATABASE_URL'), help='Target cloud PostgreSQL URL')
    args = parser.parse_args()

    if not args.target:
        raise SystemExit('Provide --target "postgresql://..." or set TARGET_DATABASE_URL')

    src_url = normalize_url(args.source)
    dst_url = normalize_url(args.target)

    with psycopg.connect(src_url, row_factory=dict_row) as src, psycopg.connect(dst_url, row_factory=dict_row) as dst:
        init_target(dst)
        for table in SERIAL_TABLES:
            count = copy_table(src, dst, table)
            print(f'{table}: {count} row(s) synced')
        files_count = copy_stored_files(src, dst)
        print(f'stored_files: {files_count} file(s) synced')

    print('Cloud database migration complete.')


if __name__ == '__main__':
    main()
