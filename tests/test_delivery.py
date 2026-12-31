"""Offline runtime regression fixtures: no network or real lead/contact data."""
import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from src import main as M


class FakeFetcher:
    requests = proxy_requests = 0

    def __init__(self, *args):
        pass

    async def init(self):
        pass

    async def close(self):
        pass


class FakeActor:
    def __init__(self, n=5000, *, old=False, closed=False, fail_at=None, zero_at=None, contact_fail=False, ppe=True):
        self.input = {'websites': [f'fixture{i}.example' for i in range(n)], 'maxBusinesses': n, 'maxConcurrency': 20, 'onlyNew': True}
        self.state = {'audited': {f'fixture{i}.example': '2026-01-01' for i in range(n)} if old else {}}
        self.closed = closed
        if closed:
            self.input['websites'] = []
            self.input['mapsDatasetId'] = 'fixtureDataset'
        self.n = n
        self.configuration = SimpleNamespace(timeout_at=None, token=None, memory_mbytes=None)
        self.log = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, error=lambda *a: None)
        self.rows = []
        self.calls = 0
        self.values = {}
        self.fail_at = fail_at
        self.zero_at = zero_at
        self.contact_fail = contact_fail
        self.ppe = ppe

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def is_at_home(self):
        return False

    async def get_input(self):
        return self.input

    async def open_dataset(self, **kw):
        return self

    async def iterate_items(self):
        for i in range(self.n):
            yield {'title': f'fixture{i}', 'website': f'fixture{i}.example', 'permanentlyClosed': self.closed}

    async def open_key_value_store(self, **kw):
        return self

    async def get_value(self, key):
        return self.state

    async def set_value(self, key, value):
        self.values[key] = value

    async def set_status_message(self, msg, **kw):
        self.status = msg

    def get_charging_manager(self):
        return self

    def get_pricing_info(self):
        return SimpleNamespace(is_pay_per_event=self.ppe)

    def calculate_max_event_charge_count_within_limit(self, event):
        return 50000

    async def push_data(self, rows, charged_event_name=None):
        self.calls += 1
        if self.calls == self.zero_at:
            return SimpleNamespace(charged_count=0, event_charge_limit_reached=True)
        self.rows.extend(rows if isinstance(rows, list) else [rows])
        if self.calls == self.fail_at:
            raise OSError('synthetic after-commit acknowledgement lost')
        return SimpleNamespace(charged_count=int(bool(charged_event_name) and self.ppe), event_charge_limit_reached=False)

    async def charge(self, event):
        if self.contact_fail:
            raise OSError('synthetic contact-charge response lost')
        return SimpleNamespace(charged_count=1, event_charge_limit_reached=False)


def run(fake):
    async def synthetic_audit(f, lead, opts):
        return {'businessName': 'fixture', 'domain': lead['_key'], 'status': 'ok', 'grade': 'A',
                'problemScore': 0, 'auditedAt': '2026-01-01T00:00:00Z'}, True, fake.contact_fail

    with patch.object(M, 'Actor', fake), patch.object(M, 'Fetcher', FakeFetcher), patch.object(M, 'audit_lead', synthetic_audit):
        asyncio.run(M.main())
    return fake.values['SUMMARY']


@pytest.mark.parametrize('case', ['old', 'closed'])
def test_all_skipped(case):
    a = FakeActor(**{case: True})
    s = run(a)
    assert a.rows == [] and s['rowsOutput'] == 0
    assert s['skippedAlreadyAudited' if case == 'old' else 'permanentlyClosedSkipped'] == 5000
    assert not s['stoppedAtTimeLimit']


def test_5000_nominal():
    a = FakeActor()
    s = run(a)
    assert len(a.rows) == len(a.state['audited']) == s['rowsOutput'] == 5000
    assert s['chargedEvents']['lead-audit'] == 5000


def test_after_commit_failure_never_replayed_or_mislabeled():
    a = FakeActor(fail_at=1001)
    s = run(a)
    assert len(a.rows) == 1001 and a.calls == 1001
    assert s['rowsOutput'] == len(a.state['audited']) == 1000
    assert s['outputUncertain'] == 1 and s['stoppedOnOutputError']
    assert not s['stoppedAtTimeLimit']
    assert s['chargedEvents']['lead-audit'] == 1000


def test_zero_charge_cap_not_reported_as_delivered():
    a = FakeActor(zero_at=1001)
    s = run(a)
    assert len(a.rows) == len(a.state['audited']) == s['rowsOutput'] == 1000
    assert a.calls == 1001 and s['stoppedAtChargeLimit']
    assert s['chargedEvents']['lead-audit'] == 1000


def test_contact_charge_failure_preserves_audit_row():
    a = FakeActor(contact_fail=True)
    s = run(a)
    assert len(a.rows) == len(a.state['audited']) == s['rowsOutput'] == 1
    assert s['chargedEvents']['lead-audit'] == 1
    assert s['chargedEvents'].get('contact-found', 0) == 0
    assert s['stoppedOnOutputError'] and s['contactChargeUncertain'] == 1


def test_non_ppe_output_not_misreported_as_paid():
    a = FakeActor(n=1000, ppe=False)
    s = run(a)
    assert len(a.rows) == len(a.state['audited']) == s['rowsOutput'] == 1000
    assert s['chargedEvents']['lead-audit'] == 0


def test_cancelled_write_not_replayed():
    a = FakeActor(n=1000)
    async def cancel_after_write(*args, **kw):
        a.calls += 1
        a.rows.append(args[0])
        raise asyncio.CancelledError()
    a.push_data = cancel_after_write
    s = run(a)
    assert a.calls == len(a.rows) == 1
    assert s['rowsOutput'] == 0 and not a.state['audited']
    assert s['outputUncertain'] == 1 and s['stoppedOnOutputError']
