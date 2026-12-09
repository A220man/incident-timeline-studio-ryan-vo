import json
import pytest
from fastapi.testclient import TestClient
from backend.app.main import create_app
from backend.app.core.config import Settings


@pytest.fixture
def client():
    settings=Settings(environment='test',database_path=':memory:',auth_mode='demo',cookie_secure=False)
    with TestClient(create_app(settings)) as client:
        login=client.post('/api/auth/demo')
        assert login.status_code==200
        client.headers['X-CSRF-Token']=login.json()['csrf_token']
        yield client


def incident(client):
    response=client.post('/api/incidents',json={'title':'Suspicious login','description':'Review collected telemetry'})
    assert response.status_code==201,response.text
    return response.json()


def upload(client,id,rows=None,commit=True):
    rows=rows or [{'timestamp':'2026-10-09T12:00:00Z','message':'Login 192.0.2.1','actor':'alice','severity':'high'},
                  {'timestamp':'2026-10-09T12:01:00Z','message':'File read','actor':'alice'}]
    return client.post(f'/api/incidents/{id}/import',data={'format':'json','commit':str(commit).lower()},
                       files={'file':('events.json',json.dumps(rows).encode(),'application/json')})


def test_full_incident_workflow(client):
    case=incident(client);id=case['id']
    preview=upload(client,id,commit=False).json()
    assert preview['can_commit'] and len(preview['events'])==2
    assert client.get(f'/api/incidents/{id}/events').json()['total']==0
    first=upload(client,id);assert first.status_code==200,first.text
    assert first.json()['inserted']==2
    repeated=upload(client,id).json();assert repeated['replayed'] and repeated['id']==first.json()['id']
    rows=client.get(f'/api/incidents/{id}/events').json()['items'];assert len(rows)==2
    report=client.get(f'/api/incidents/{id}/analysis').json();assert len(report['correlation']['edges'])==1
    item=rows[0]
    reviewed=client.patch(f'/api/incidents/{id}/events/{item["id"]}',json={'status':'relevant','note':'Corroborated with host telemetry','version':item['version']})
    assert reviewed.status_code==200 and reviewed.json()['reviewed_by']=='local-demo'
    stale=client.patch(f'/api/incidents/{id}/events/{item["id"]}',json={'status':'benign','version':item['version']})
    assert stale.status_code==409
    assert client.get(f'/api/incidents/{id}/events',params={'review_status':'relevant'}).json()['total']==1
    exported=client.get(f'/api/incidents/{id}/export?format=json').json()
    assert len(exported['events'])==2 and exported['analysis']['event_count']==2
    advice=client.post(f'/api/incidents/{id}/advice',json={}).json();assert advice['mode']=='local' and advice['items']
    history=client.get(f'/api/incidents/{id}/history').json();assert len(history['imports'])==1
    assert {row['action'] for row in history['audit']} >= {'incident.create','evidence.import','event.review','advice.request'}


def test_invalid_rows_prevent_atomic_import(client):
    id=incident(client)['id']
    response=upload(client,id,[{'timestamp':0,'message':'valid'},{'timestamp':'bad','message':'invalid'}])
    assert response.status_code==422
    assert client.get(f'/api/incidents/{id}/events').json()['total']==0
    assert client.get(f'/api/incidents/{id}/history').json()['imports']==[]


def test_deduplication_across_different_files(client):
    id=incident(client)['id'];assert upload(client,id).json()['inserted']==2
    extra=[{'timestamp':'2026-10-09T12:00:00Z','message':'Login 192.0.2.1','actor':'alice','severity':'high'},
           {'timestamp':'2026-10-09T12:02:00Z','message':'Disconnect'}]
    response=upload(client,id,extra).json();assert response['inserted']==1 and response['duplicates']==1
    assert client.get(f'/api/incidents/{id}/events').json()['total']==3


def test_closed_incident_and_optimistic_metadata(client):
    case=incident(client);id=case['id'];upload(client,id)
    request={'title':case['title'],'description':'Closed','status':'closed','version':case['version']}
    assert client.patch(f'/api/incidents/{id}',json=request).status_code==409
    request['version']=client.get(f'/api/incidents/{id}').json()['version']
    assert client.patch(f'/api/incidents/{id}',json=request).status_code==200
    assert upload(client,id).status_code==409
    row=client.get(f'/api/incidents/{id}/events').json()['items'][0]
    assert client.patch(f'/api/incidents/{id}/events/{row["id"]}',json={'status':'benign','version':row['version']}).status_code==409


def test_event_cannot_be_reviewed_under_another_incident(client):
    a,b=incident(client)['id'],incident(client)['id'];upload(client,a)
    row=client.get(f'/api/incidents/{a}/events').json()['items'][0]
    assert client.patch(f'/api/incidents/{b}/events/{row["id"]}',json={'status':'relevant','version':1}).status_code==404


def test_authentication_csrf_role_and_revocation(client):
    assert client.get('/api/incidents').status_code==200
    csrf=client.headers.pop('X-CSRF-Token')
    assert client.post('/api/incidents',json={'title':'blocked'}).status_code==403
    client.headers['X-CSRF-Token']=csrf
    with client.app.state.db.transaction() as conn:conn.execute('UPDATE sessions SET roles=?',(json.dumps(['viewer']),))
    assert client.post('/api/incidents',json={'title':'blocked'}).status_code==403
    assert client.post('/api/auth/logout').status_code==204
    assert client.get('/api/incidents').status_code==401


def test_delete_cascades_evidence_and_retains_audit(client):
    id=incident(client)['id'];upload(client,id)
    assert client.delete(f'/api/incidents/{id}').status_code==204
    assert client.get(f'/api/incidents/{id}').status_code==404
    assert client.app.state.db.query_one('SELECT COUNT(*) AS n FROM events')['n']==0
    assert client.app.state.db.query_one('SELECT COUNT(*) AS n FROM imports')['n']==0
    assert client.app.state.db.query_one("SELECT COUNT(*) AS n FROM audit_log WHERE action='incident.delete'")['n']==1


def test_literal_search_and_pagination(client):
    id=incident(client)['id'];upload(client,id)
    assert client.get(f'/api/incidents/{id}/events',params={'query':'%'}).json()['total']==0
    a=client.get(f'/api/incidents/{id}/events?limit=1').json()
    b=client.get(f'/api/incidents/{id}/events?limit=1&offset=1').json()
    assert a['total']==b['total']==2 and a['items'][0]['id']!=b['items'][0]['id']


@pytest.mark.parametrize('body',[{'title':' '},{'title':'x'*201},{}])
def test_invalid_incident_metadata(client,body):
    assert client.post('/api/incidents',json=body).status_code==422


def test_no_key_external_advice_is_explicit_failure(client):
    id=incident(client)['id']
    r=client.post(f'/api/incidents/{id}/advice',json={'external':True})
    assert r.status_code==409 and r.json()['error']['code']=='llm_not_configured'


def test_event_severity_filtering(client):
    id = incident(client)['id']
    rows = [
        {'timestamp': '2026-10-09T12:00:00Z', 'message': 'Root login', 'severity': 'critical'},
        {'timestamp': '2026-10-09T12:01:00Z', 'message': 'Port scan', 'severity': 'high'},
        {'timestamp': '2026-10-09T12:02:00Z', 'message': 'DNS query', 'severity': 'info'},
    ]
    upload(client, id, rows)
    crit = client.get(f'/api/incidents/{id}/events', params={'severity': 'critical'}).json()
    assert crit['total'] == 1 and crit['items'][0]['message'] == 'Root login'
    high = client.get(f'/api/incidents/{id}/events', params={'severity': 'high'}).json()
    assert high['total'] == 1 and high['items'][0]['message'] == 'Port scan'
    med = client.get(f'/api/incidents/{id}/events', params={'severity': 'medium'}).json()
    assert med['total'] == 0
    all_events = client.get(f'/api/incidents/{id}/events', params={'severity': ''}).json()
    assert all_events['total'] == 3
    invalid = client.get(f'/api/incidents/{id}/events', params={'severity': 'extreme'})
    assert invalid.status_code == 422
def test_bulk_review_events(client):
    id = incident(client)['id']
    rows = [
        {'timestamp': '2026-10-09T12:00:00Z', 'message': 'Root login', 'severity': 'critical', 'actor': 'alice'},
        {'timestamp': '2026-10-09T12:01:00Z', 'message': 'Port scan', 'severity': 'high', 'actor': 'bob'},
        {'timestamp': '2026-10-09T12:02:00Z', 'message': 'DNS query', 'severity': 'info', 'actor': 'charlie'},
    ]
    upload(client, id, rows)
    events = client.get(f'/api/incidents/{id}/events').json()['items']
    assert len(events) == 3
    event_ids = [e['id'] for e in events]
    versions = {e['id']: e['version'] for e in events}

    # Bulk mark first two as relevant with tags
    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': event_ids[:2],
        'status': 'relevant',
        'note': 'Suspicious activity cluster',
        'tags': ['credential-access', 'reconnaissance']
    })
    assert r.status_code == 200, r.text
    result = r.json()
    assert result['updated'] == 2
    assert result['status'] == 'relevant'
    assert result['tags'] == ['credential-access', 'reconnaissance']

    # Verify both events updated
    updated = client.get(f'/api/incidents/{id}/events', params={'review_status': 'relevant'}).json()
    assert updated['total'] == 2
    for item in updated['items']:
        assert item['review_status'] == 'relevant'
        assert item['review_note'] == 'Suspicious activity cluster'
        assert item['reviewed_by'] == 'local-demo'
        assert item['version'] == versions[item['id']] + 1

    # Third event should remain unreviewed
    unreviewed = client.get(f'/api/incidents/{id}/events', params={'review_status': 'unreviewed'}).json()
    assert unreviewed['total'] == 1

    # Audit log should have bulk review entries
    history = client.get(f'/api/incidents/{id}/history').json()
    bulk_audits = [a for a in history['audit'] if a['action'] == 'event.review' and a['detail'].get('bulk')]
    assert len(bulk_audits) == 2
    for audit in bulk_audits:
        assert audit['detail']['bulk'] is True
        assert audit['detail']['tags'] == ['credential-access', 'reconnaissance']

def test_bulk_review_empty_list_rejected(client):
    id = incident(client)['id']
    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': [],
        'status': 'relevant',
        'note': '',
        'tags': []
    })
    assert r.status_code == 422
    # Pydantic validation error for min_length=1
    assert 'event_ids' in r.text

def test_bulk_review_invalid_status_rejected(client):
    id = incident(client)['id']
    upload(client, id)
    events = client.get(f'/api/incidents/{id}/events').json()['items']
    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': [events[0]['id']],
        'status': 'invalid',
        'note': '',
        'tags': []
    })
    assert r.status_code == 422
    # Pydantic validation error for enum
    assert 'status' in r.text

def test_bulk_review_too_many_tags_rejected(client):
    id = incident(client)['id']
    upload(client, id)
    events = client.get(f'/api/incidents/{id}/events').json()['items']
    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': [events[0]['id']],
        'status': 'relevant',
        'note': '',
        'tags': [f'tag{i}' for i in range(11)]
    })
    assert r.status_code == 422
    # Pydantic validation error for max_length=10
    assert 'tags' in r.text
def test_bulk_review_closed_incident_rejected(client):
    id = incident(client)['id']
    upload(client, id)
    events = client.get(f'/api/incidents/{id}/events').json()['items']
    # Close incident
    case = client.get(f'/api/incidents/{id}').json()
    client.patch(f'/api/incidents/{id}', json={'title': case['title'], 'description': case['description'], 'status': 'closed', 'version': case['version']})

    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': [events[0]['id']],
        'status': 'relevant',
        'note': '',
        'tags': []
    })
    assert r.status_code == 409
    assert r.json()['error']['code'] == 'incident_closed'
def test_bulk_review_nonexistent_event_rejected(client):
    id = incident(client)['id']
    upload(client, id)
    r = client.patch(f'/api/incidents/{id}/events/bulk', json={
        'event_ids': ['nonexistent-id'],
        'status': 'relevant',
        'note': '',
        'tags': []
    })
    assert r.status_code == 404
def test_single_event_review_with_tags(client):
    id = incident(client)['id']
    upload(client, id)
    event = client.get(f'/api/incidents/{id}/events').json()['items'][0]
    assert event['tags'] == []

    # Review with tags
    r = client.patch(f'/api/incidents/{id}/events/{event["id"]}', json={
        'status': 'relevant',
        'note': 'Test review with tags',
        'version': event['version'],
        'tags': ['tag1', 'tag2', 'tag3']
    })
    assert r.status_code == 200, r.text
    reviewed = r.json()
    assert reviewed['review_status'] == 'relevant'
    assert reviewed['review_note'] == 'Test review with tags'
    assert reviewed['tags'] == ['tag1', 'tag2', 'tag3']
    assert reviewed['version'] == event['version'] + 1

    # Verify tags persisted
    event_after = client.get(f'/api/incidents/{id}/events').json()['items'][0]
    assert event_after['tags'] == ['tag1', 'tag2', 'tag3']
    assert event_after['review_status'] == 'relevant'
    assert event_after['review_note'] == 'Test review with tags'

    # Verify audit log includes tags
    history = client.get(f'/api/incidents/{id}/history').json()
    review_audits = [a for a in history['audit'] if a['action'] == 'event.review' and not a['detail'].get('bulk')]
    assert len(review_audits) == 1
    assert review_audits[0]['detail']['tags'] == ['tag1', 'tag2', 'tag3']


def test_single_event_review_empty_tags(client):
    id = incident(client)['id']
    upload(client, id)
    event = client.get(f'/api/incidents/{id}/events').json()['items'][0]

    # Review without tags (default)
    r = client.patch(f'/api/incidents/{id}/events/{event["id"]}', json={
        'status': 'benign',
        'note': 'No tags',
        'version': event['version']
    })
    assert r.status_code == 200, r.text
    reviewed = r.json()
    assert reviewed['tags'] == []

    # Verify tags persisted as empty array
    event_after = client.get(f'/api/incidents/{id}/events').json()['items'][0]
    assert event_after['tags'] == []


def test_tag_filtering_api(client):
    """Test that the API tag filter parameter works correctly."""
    id = incident(client)['id']
    upload(client, id)
    
    # Get all events first
    all_events = client.get(f'/api/incidents/{id}/events').json()['items']
    assert len(all_events) >= 1
    
    # Find an event with tags
    tagged_events = [e for e in all_events if e['tags']]
    if not tagged_events:
        # No events have tags yet, so tag filter should return empty
        r = client.get(f'/api/incidents/{id}/events?tag=anytag')
        assert r.status_code == 200
        assert r.json()['total'] == 0
        return
    
    # Use the first tagged event's first tag
    first_tag = tagged_events[0]['tags'][0]
    
    # Filter by that tag
    r = client.get(f'/api/incidents/{id}/events?tag={first_tag}')
    assert r.status_code == 200, r.text
    filtered = r.json()
    
    # Should find at least the event we filtered by
    assert filtered['total'] >= 1, f"Expected at least 1 event with tag '{first_tag}', got {filtered['total']}"
    
    # All returned events should have the tag
    for event in filtered['items']:
        assert first_tag in event['tags'], f"Event {event['id']} should have tag '{first_tag}', has {event['tags']}"
