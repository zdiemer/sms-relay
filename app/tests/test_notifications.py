import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sms_relay import worker
from sms_relay.models import MessageStatus
from sms_relay.notifications import publish, topic_for


def config():
    return SimpleNamespace(ntfy_url='http://ntfy', ntfy_user='alerts', ntfy_password='private',
        notification_routes={
            'talaria': {'topic': 'talaria', 'to': '+12025550101',
                        'bodyPattern': r'^\d+ (?:listings ending soon!|new listings found!) '},
            'grafana': {'topic': 'alerts', 'to': '+12025550101'},
        })


def test_owner_listing_only():
    with patch('sms_relay.notifications.settings', config()):
        assert topic_for('talaria', '+12025550101', '2 new listings found! items') == 'talaria'
        assert topic_for('talaria', '+12025550102', '2 new listings found! items') is None
        assert topic_for('talaria', '+12025550101', 'Your Talaria confirmation code is: 1234') is None
        assert topic_for('talaria', '+12025550101', 'TALARIA ALERT system') is None
        assert topic_for('unconfigured', '+12025550101', 'anything') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [httpx.Response(401, request=httpx.Request('POST','http://ntfy')),
    httpx.Response(200, json={}, request=httpx.Request('POST','http://ntfy'))])
async def test_invalid_ntfy_receipt_is_failure(response):
    with patch('sms_relay.notifications.settings', config()), patch('httpx.AsyncClient') as factory:
        factory.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        with pytest.raises((httpx.HTTPError, ValueError)):
            await publish(SimpleNamespace(notification_topic='alerts', body='test', service='test'))


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_worker_selects_exactly_one_channel(failure):
    stop = asyncio.Event()
    message = SimpleNamespace(id='test', transport='ntfy', notification_topic='alerts',
                              to_number='+12025550101', body='test', attempts=0, error=None)
    session = AsyncMock()
    maker = MagicMock()
    maker.return_value.__aenter__.return_value = session
    provider = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(provider_message_id='sms-id')))
    async def ntfy(_):
        stop.set()
        if failure:
            raise httpx.ConnectError('unavailable')
        return 'ntfy-id'
    with patch.object(worker, 'get_sessionmaker', return_value=maker), \
         patch.object(worker, 'get_provider', return_value=provider), \
         patch.object(worker, '_requeue_stuck', new=AsyncMock()), \
         patch.object(worker, '_claim_next', new=AsyncMock(return_value=message)), \
         patch.object(worker, 'publish', side_effect=ntfy):
        await worker.send_loop(stop)
    if failure:
        assert message.transport == 'sms-fallback'
        assert message.status == MessageStatus.SENT
        provider.send.assert_awaited_once()
        assert session.commit.await_count == 2
    else:
        assert message.status == MessageStatus.PUBLISHED
        provider.send.assert_not_awaited()


def alert():
    return {'alerts':[{'status':'firing', 'fingerprint':'test', 'startsAt':'2026-10-19T00:00:00Z',
                      'labels':{'alertname':'Test'},'annotations':{'summary':'test'}}]}


def test_grafana_auth_size_validation_and_dedup(client):
    settings = config()
    settings.api_keys = {'grafana-test': 'grafana', 'caller-test':'talaria'}
    with patch('sms_relay.auth.settings', settings), patch('sms_relay.routes.grafana.settings', settings):
        assert client.post('/api/v1/grafana',json=alert()).status_code == 401
        assert client.post('/api/v1/grafana',json=alert(),headers={'X-API-Key':'caller-test'}).status_code == 403
        headers={'Authorization':'Bearer grafana-test'}
        assert client.post('/api/v1/grafana',content=b'x'*65537,headers=headers).status_code == 413
        assert client.post('/api/v1/grafana',json={'alerts':[None]},headers=headers).status_code == 400
        malformed = alert(); malformed['alerts'][0]['annotations'] = None
        assert client.post('/api/v1/grafana',json=malformed,headers=headers).status_code == 400
        first=client.post('/api/v1/grafana',json=alert(),headers=headers)
        second=client.post('/api/v1/grafana',json=alert(),headers=headers)
        assert first.status_code == second.status_code == 202
        messages=client.get('/api/v1/messages?direction=outbound',headers=headers).json()['messages']
        assert len(messages) == 1
        payload=alert();payload['alerts'][0]['status']='resolved'
        assert client.post('/api/v1/grafana',json=payload,headers=headers).status_code == 202
        assert len(client.get('/api/v1/messages?direction=outbound',headers=headers).json()['messages']) == 2
        assert client.get('/api/v1/grafana',headers=headers).status_code == 405


@pytest.mark.asyncio
async def test_existing_database_migration_preserves_rows(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sms_relay import db
    engine = create_async_engine('sqlite+aiosqlite:///' + str(tmp_path / 'old.db'))
    async with engine.begin() as conn:
        await conn.execute(text('CREATE TABLE messages (id TEXT PRIMARY KEY, body TEXT)'))
        await conn.execute(text("INSERT INTO messages VALUES ('old', 'preserved')"))
    with patch.object(db, 'get_engine', return_value=engine):
        await db.init_db()
        await db.init_db()
    async with engine.connect() as conn:
        row = (await conn.execute(text('SELECT body,transport,notification_topic,notification_priority,'
                                       'notification_title,notification_click FROM messages'))).one()
        assert tuple(row) == ('preserved', 'sms', None, 3, None, None)
    await engine.dispose()


def test_grouped_webhook_order_dedup_and_priorities(client):
    settings = config()
    settings.api_keys = {'group-test': 'grafana'}
    headers = {'Authorization': 'Bearer group-test'}
    def item(app, status='firing', severity='warning'):
        return {'status': status, 'fingerprint': 'group-'+app, 'startsAt': '2026-10-25T01:00:00Z',
                'labels': {'alertname': 'Arr application health warning', 'app': app,
                           'checks': 'IndexerStatusCheck', 'severity': severity},
                'annotations': {'summary': 'Persistent warning'}}
    with patch('sms_relay.auth.settings', settings), patch('sms_relay.routes.grafana.settings', settings):
        before = client.get('/api/v1/messages', headers=headers).json()['total']
        payload = {'alerts': [item('sonarr'), item('radarr')]}
        first = client.post('/api/v1/grafana', json=payload, headers=headers)
        assert first.json() == {'accepted': 2, 'notifications': 1}
        payload['alerts'].reverse()
        assert client.post('/api/v1/grafana', json=payload, headers=headers).status_code == 202
        result = client.get('/api/v1/messages', headers=headers).json()
        assert result['total'] == before + 1
        msg = result['messages'][0]
        assert 'app=sonarr' in msg['body'] and 'app=radarr' in msg['body']
        assert 'IndexerStatusCheck' in msg['body'] and msg['notification_priority'] == 3
        payload = {'alerts': [item('sonarr', 'resolved'), item('radarr', 'resolved')]}
        client.post('/api/v1/grafana', json=payload, headers=headers)
        msg = client.get('/api/v1/messages', headers=headers).json()['messages'][0]
        assert msg['notification_priority'] == 1
        assert 'Persistent warning' not in msg['body']
        payload = {'alerts': [item('sonarr'), item('critical', severity='critical')]}
        client.post('/api/v1/grafana', json=payload, headers=headers)
        assert client.get('/api/v1/messages', headers=headers).json()['messages'][0]['notification_priority'] == 4
        payload = {'alerts': [item('critical', 'resolved', 'critical')]}
        client.post('/api/v1/grafana', json=payload, headers=headers)
        # A critical recovery is there to read, not to buzz: low, not default.
        assert client.get('/api/v1/messages', headers=headers).json()['messages'][0]['notification_priority'] == 2


@pytest.mark.asyncio
async def test_ntfy_priority_survives_publication():
    http = AsyncMock()
    http.post.return_value = httpx.Response(200, json={'event':'message','id':'receipt'}, request=httpx.Request('POST','http://ntfy'))
    with patch('sms_relay.notifications.settings', config()), patch('httpx.AsyncClient') as factory:
        factory.return_value.__aenter__.return_value = http
        await publish(SimpleNamespace(notification_topic='alerts', body='recovered', service='grafana', notification_priority=1))
    assert http.post.call_args.kwargs['json']['priority'] == 1


def test_no_data_says_unknown_not_the_rule_summary(client):
    # 2026-12-24: node-3 went down, its exporter went with it, and Grafana's
    # DatasourceNoData carried the SSD rule's summary to the phone as
    # "has less than 20% free space". The disk was 41% full.
    settings = config()
    settings.api_keys = {'nodata-test': 'grafana'}
    headers = {'Authorization': 'Bearer nodata-test'}
    def nodata(status='firing'):
        return {'alerts': [{'status': status, 'fingerprint': 'nodata-ssd', 'startsAt': '2026-12-24T02:29:00Z',
                            'labels': {'alertname': 'DatasourceNoData', 'rulename': 'PostgreSQL dedicated SSD above 80%',
                                       'severity': 'critical'},
                            'annotations': {'summary': 'Talaria PostgreSQL SSD has less than 20% free space.'},
                            'generatorURL': 'https://stack.grafana.net/alerting/grafana/sh-postgres-ssd-disk/view'}]}
    with patch('sms_relay.auth.settings', settings), patch('sms_relay.routes.grafana.settings', settings):
        assert client.post('/api/v1/grafana', json=nodata(), headers=headers).status_code == 202
        msg = client.get('/api/v1/messages', headers=headers).json()['messages'][0]
        assert msg['notification_title'] == 'Stopped reporting: PostgreSQL dedicated SSD above 80%'
        assert msg['body'].startswith('[STOPPED REPORTING] PostgreSQL dedicated SSD above 80%: Stopped reporting')
        assert 'less than 20% free' not in msg['body'] and 'DatasourceNoData' not in msg['body']
        assert msg['notification_priority'] == 3
        assert msg['notification_click'] == 'https://stack.grafana.net/alerting/grafana/sh-postgres-ssd-disk/view'
        client.post('/api/v1/grafana', json=nodata('resolved'), headers=headers)
        msg = client.get('/api/v1/messages', headers=headers).json()['messages'][0]
        assert msg['notification_title'] == 'Resolved: PostgreSQL dedicated SSD above 80%'
        assert 'Reporting again.' in msg['body']


def test_title_names_the_alert_and_counts_the_group(client):
    settings = config()
    settings.api_keys = {'title-test': 'grafana'}
    headers = {'Authorization': 'Bearer title-test'}
    def item(node, severity, url='https://stack.grafana.net/alerting/x/view'):
        return {'status': 'firing', 'fingerprint': 'title-'+node, 'startsAt': '2026-12-24T02:16:00Z',
                'labels': {'alertname': 'Node not Ready', 'node': node, 'severity': severity},
                'annotations': {'summary': f'Node {node} has not been Ready for ten minutes.'},
                'generatorURL': url}
    with patch('sms_relay.auth.settings', settings), patch('sms_relay.routes.grafana.settings', settings):
        payload = {'alerts': [item('zachd-ubuntu-3', 'critical'),
                              item('zachd-ubuntu-4', 'warning', 'http://not-https.invalid/x')]}
        assert client.post('/api/v1/grafana', json=payload, headers=headers).status_code == 202
        msg = client.get('/api/v1/messages', headers=headers).json()['messages'][0]
        assert msg['notification_title'] == 'Firing: Node not Ready (+1 more)'
        assert msg['notification_click'] == 'https://stack.grafana.net/alerting/x/view'
        # A link that is not https is dropped, not forwarded.
        payload = {'alerts': [item('zachd-ubuntu-5', 'warning', 'http://not-https.invalid/x')]}
        client.post('/api/v1/grafana', json=payload, headers=headers)
        msg = client.get('/api/v1/messages', headers=headers).json()['messages'][0]
        assert msg['notification_title'] == 'Firing: Node not Ready' and msg['notification_click'] is None


@pytest.mark.asyncio
async def test_publish_sends_title_and_click_when_present():
    sent = []
    async def post(url, auth, json):
        sent.append(json)
        return httpx.Response(200, json={'event': 'message', 'id': 'x'}, request=httpx.Request('POST', url))
    with patch('sms_relay.notifications.settings', config()), patch('httpx.AsyncClient') as factory:
        factory.return_value.__aenter__.return_value.post = post
        await publish(SimpleNamespace(notification_topic='alerts', body='b', service='grafana',
                                      notification_title='Firing: X', notification_click='https://g/x'))
        await publish(SimpleNamespace(notification_topic='talaria', body='b', service='talaria'))
    assert sent[0]['title'] == 'Firing: X' and sent[0]['click'] == 'https://g/x'
    assert sent[1]['title'] == 'talaria' and 'click' not in sent[1]
