"""Transactional incident workspace, replay-safe imports and analyst decisions."""
from __future__ import annotations
import json
import uuid
from ..core.db import Database, utcnow
from .analysis import correlate
from .normalization import MAX_ROWS
from ..core.errors import AppError


def audit(conn, actor, action, target, detail):
    conn.execute('INSERT INTO audit_log(actor,action,target,detail,created_at) VALUES(?,?,?,?,?)',
                 (actor, action, target, json.dumps(detail, ensure_ascii=False), utcnow()))


def incident(db: Database, id: str) -> dict:
    row = db.query_one('SELECT * FROM incidents WHERE id=?', (id,))
    if row is None:
        raise AppError(404, 'incident_not_found', 'Incident was not found')
    return dict(row)


def create_incident(db: Database, title: str, description: str, actor: str) -> dict:
    id, now = str(uuid.uuid4()), utcnow()
    with db.transaction() as conn:
        conn.execute('INSERT INTO incidents VALUES(?,?,?,?,?,?,?,?)',
                     (id, title.strip(), description.strip(), 'open', 1, actor, now, now))
        audit(conn, actor, 'incident.create', id, {'title': title.strip()})
    return incident(db, id)


def list_incidents(db: Database, limit: int, offset: int) -> dict:
    rows = db.query('''SELECT i.*, (SELECT COUNT(*) FROM events e WHERE e.incident_id=i.id) AS event_count,
                       (SELECT COUNT(*) FROM events e WHERE e.incident_id=i.id AND e.review_status='unreviewed') AS unreviewed_count
                       FROM incidents i ORDER BY i.updated_at DESC,i.id LIMIT ? OFFSET ?''', (limit, offset))
    return {'items': [dict(row) for row in rows], 'total': db.query_one('SELECT COUNT(*) AS n FROM incidents')['n']}


def update_incident(db: Database, id: str, title: str, description: str, status: str, version: int, actor: str) -> dict:
    with db.transaction() as conn:
        old = conn.execute('SELECT * FROM incidents WHERE id=?', (id,)).fetchone()
        if old is None:
            raise AppError(404, 'incident_not_found', 'Incident was not found')
        if old['version'] != version:
            raise AppError(409, 'version_conflict', 'Incident changed; refresh before saving')
        conn.execute('UPDATE incidents SET title=?,description=?,status=?,version=version+1,updated_at=? WHERE id=?',
                     (title.strip(), description.strip(), status, utcnow(), id))
        audit(conn, actor, 'incident.update', id, {'previous_status': old['status'], 'status': status, 'version': version + 1})
    return incident(db, id)




def _event(row) -> dict:
    result = json.loads(row['payload'])
    result.update({key: row[key] for key in ['id', 'incident_id', 'import_id', 'review_status', 'review_note', 'reviewed_by', 'version', 'updated_at']})
    result['tags'] = json.loads(row['tags']) if row['tags'] else []
    return result


def list_events(db: Database, id: str, limit: int = 200, offset: int = 0,
                source: str = '', review_status: str = '', query: str = '', severity: str = '',
                component: str = '', tag: str = '') -> dict:
    incident(db, id)
    clauses, params = ['incident_id=?'], [id]
    if source:
        clauses.append('source=?'); params.append(source)
    if review_status:
        clauses.append('review_status=?'); params.append(review_status)
    if severity:
        clauses.append('severity=?'); params.append(severity)
    if query:
        clauses.append('instr(lower(payload),lower(?)) > 0'); params.append(query)
    if component:
        component_event_ids = _get_component_event_ids(db, id, component)
        if component_event_ids:
            placeholders = ','.join('?' for _ in component_event_ids)
            clauses.append(f'id IN ({placeholders})')
            params.extend(component_event_ids)
        else:
            return {'items': [], 'total': 0, 'limit': limit, 'offset': offset}
    if tag:
        # Split comma-separated tags and add INSTR clause for each
        tags = [t.strip() for t in tag.split(",") if t.strip()]
        if tags:
            for t in tags:
                clauses.append("INSTR(tags, ?) > 0")
                params.append(t)
    where = ' AND '.join(clauses)
    rows = db.query(f'SELECT * FROM events WHERE {where} ORDER BY timestamp,id LIMIT ? OFFSET ?', (*params, limit, offset))
    total = db.query_one(f'SELECT COUNT(*) AS n FROM events WHERE {where}', params)['n']
    return {'items': [_event(row) for row in rows], 'total': total, 'limit': limit, 'offset': offset}


def _get_component_event_ids(db: Database, incident_id: str, component_id: str) -> list[str]:
    events = all_events(db, incident_id)
    correlation = correlate(events)
    for comp in correlation['components']:
        if comp['event_ids'][0] == component_id:
            return comp['event_ids']
    return []


def all_events(db: Database, id: str) -> list[dict]:
    return list_events(db, id, MAX_ROWS)['items']


def list_components(db: Database, incident_id: str, window_seconds: float = 300) -> list[dict]:
    incident(db, incident_id)
    events = all_events(db, incident_id)
    correlation = correlate(events, window_seconds)
    return [
        {
            'component_id': comp['event_ids'][0],
            'size': comp['size'],
            'start': comp['start'],
            'end': comp['end'],
            'duration_seconds': comp['duration_seconds'],
            'event_ids': comp['event_ids'],
        }
        for comp in correlation['components']
    ]


def import_events(db: Database, id: str, preview: dict, format: str, zone: str, unit: str, actor: str) -> dict:
    if not preview['can_commit'] or preview['errors']:
        raise AppError(422, 'import_has_errors', 'Resolve every invalid row before committing this upload')
    import_id, now = str(uuid.uuid4()), utcnow()
    with db.transaction() as conn:
        case = conn.execute('SELECT status FROM incidents WHERE id=?', (id,)).fetchone()
        if case is None:
            raise AppError(404, 'incident_not_found', 'Incident was not found')
        if case['status'] != 'open':
            raise AppError(409, 'incident_closed', 'Reopen this incident before importing evidence')
        existing = conn.execute('SELECT * FROM imports WHERE incident_id=? AND upload_sha256=? AND default_zone=? AND epoch_unit=?',
                                (id, preview['upload_sha256'], zone, unit)).fetchone()
        if existing is not None:
            return {**dict(existing), 'replayed': True}
        seen = {row['fingerprint'] for row in conn.execute('SELECT fingerprint FROM events WHERE incident_id=?', (id,))}
        additions = [row for row in preview['events'] if row['fingerprint'] not in seen]
        if len(seen) + len(additions) > MAX_ROWS:
            raise AppError(422, 'incident_limit', 'An incident supports at most 10000 unique events')
        duplicates = preview['input_rows'] - len(additions)
        conn.execute('INSERT INTO imports VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                     (import_id, id, preview['upload_sha256'], format, zone, unit, preview['input_rows'], len(additions), duplicates, actor, now))
        for row in additions:
            event_id = str(uuid.uuid4())
            conn.execute('''INSERT INTO events(id,incident_id,import_id,fingerprint,timestamp,source,severity,payload,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?)''',
                         (event_id, id, import_id, row['fingerprint'], row['timestamp'], row['source'],
                          row['severity'], json.dumps(row, ensure_ascii=False), now))
        conn.execute('UPDATE incidents SET updated_at=?,version=version+1 WHERE id=?', (now, id))
        audit(conn, actor, 'evidence.import', id, {'import_id': import_id, 'upload_sha256': preview['upload_sha256'],
                                               'inserted': len(additions), 'duplicates': duplicates})
    return {**dict(db.query_one('SELECT * FROM imports WHERE id=?', (import_id,))), 'replayed': False}


def review_event(db: Database, incident_id: str, event_id: str, status: str, note: str, version: int, actor: str, tags: list[str] | None = None) -> dict:
    if tags is None:
        tags = []
    with db.transaction() as conn:
        case = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
        if case is None:
            raise AppError(404, 'incident_not_found', 'Incident was not found')
        if case['status'] != 'open':
            raise AppError(409, 'incident_closed', 'Reopen this incident before changing review decisions')
        row = conn.execute('SELECT * FROM events WHERE id=? AND incident_id=?', (event_id, incident_id)).fetchone()
        if row is None:
            raise AppError(404, 'event_not_found', 'Event was not found in this incident')
        if row['version'] != version:
            raise AppError(409, 'version_conflict', 'Event changed; refresh before saving the decision')
        import json
        tags_json = json.dumps(tags)
        conn.execute('UPDATE events SET review_status=?,review_note=?,reviewed_by=?,tags=?,version=version+1,updated_at=? WHERE id=?',
                     (status, note.strip(), actor, tags_json, utcnow(), event_id))
        audit(conn, actor, 'event.review', incident_id, {'event_id': event_id, 'previous_status': row['review_status'],
                                                     'status': status, 'version': version + 1, 'note': note.strip(), 'tags': tags})
        conn.execute('UPDATE incidents SET updated_at=?,version=version+1 WHERE id=?', (utcnow(), incident_id))
        result = conn.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()
    return _event(result)

def bulk_review_events(db: Database, incident_id: str, event_ids: list[str], status: str, note: str, tags: list[str], actor: str) -> dict:
    """Review multiple events in a single transaction. All must succeed or all fail."""
    if not event_ids:
        raise AppError(400, 'no_events', 'At least one event ID is required')
    if status not in ('unreviewed', 'relevant', 'benign'):
        raise AppError(422, 'invalid_status', 'Status must be unreviewed, relevant, or benign')
    if len(tags) > 10:
        raise AppError(422, 'too_many_tags', 'Maximum 10 tags allowed')
    for tag in tags:
        if not tag or len(tag) > 64:
            raise AppError(422, 'invalid_tag', 'Tags must be 1-64 characters')

    with db.transaction() as conn:
        case = conn.execute('SELECT status FROM incidents WHERE id=?', (incident_id,)).fetchone()
        if case is None:
            raise AppError(404, 'incident_not_found', 'Incident was not found')
        if case['status'] != 'open':
            raise AppError(409, 'incident_closed', 'Reopen this incident before changing review decisions')

        placeholders = ','.join('?' for _ in event_ids)
        rows = conn.execute(
            f'SELECT id, version, review_status, review_note, reviewed_by FROM events WHERE id IN ({placeholders}) AND incident_id=?',
            (*event_ids, incident_id)
        ).fetchall()

        if len(rows) != len(event_ids):
            found_ids = {row['id'] for row in rows}
            missing = [eid for eid in event_ids if eid not in found_ids]
            raise AppError(404, 'event_not_found', f'Events not found in this incident: {", ".join(missing)}')

        now = utcnow()
        updated = 0
        import json
        tags_json = json.dumps(tags)
        for row in rows:
            conn.execute(
                'UPDATE events SET review_status=?, review_note=?, reviewed_by=?, tags=?, version=version+1, updated_at=? WHERE id=?',
                (status, note.strip(), actor, tags_json, now, row['id'])
            )
            audit(conn, actor, 'event.review', incident_id, {
                'event_id': row['id'],
                'previous_status': row['review_status'],
                'status': status,
                'version': row['version'] + 1,
                'note': note.strip(),
                'bulk': True,
                'tags': tags
            })
            updated += 1

        conn.execute('UPDATE incidents SET updated_at=?, version=version+1 WHERE id=?', (now, incident_id))

    return {'updated': updated, 'status': status, 'tags': tags}


def delete_incident(db: Database, id: str, actor: str):
    with db.transaction() as conn:
        cursor = conn.execute('DELETE FROM incidents WHERE id=?', (id,))
        if not cursor.rowcount:
            raise AppError(404, 'incident_not_found', 'Incident was not found')
        audit(conn, actor, 'incident.delete', id, {})


def history(db: Database, id: str) -> dict:
    incident(db, id)
    return {'imports': [dict(row) for row in db.query('SELECT * FROM imports WHERE incident_id=? ORDER BY created_at DESC,id', (id,))],
            'audit': [{**dict(row), 'detail': json.loads(row['detail'])} for row in db.query('SELECT * FROM audit_log WHERE target=? ORDER BY id DESC LIMIT 200', (id,))]}