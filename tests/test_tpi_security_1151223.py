"""Security regressions (1151223): other web pages and DNS-rebound hosts cannot read or drive the local app.

Every test uses fictional fixture data. The CLI agent is a fake Python one-liner; no real model CLI runs.
"""
from __future__ import annotations

import http.client
import json
import sys
import unittest

import _tpi_server as srv
import _tpi_outbox_util as ou
from agent_bridge import AGENT_PATH

EVIL = "https://evil.example"
CROSS = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
CROSS_GET = {"Sec-Fetch-Site": "cross-site"}  # a no-cors cross-site GET may carry no Origin at all


def port() -> int:
    return srv.SERVER.server_address[1]


def raw(method: str, path: str, headers: dict | None = None, body=None, ctype: str = "text/plain"):
    """Low-level request so the test controls Host, Origin and Content-Type exactly as a browser would send."""
    conn = http.client.HTTPConnection("127.0.0.1", port(), timeout=20)
    hdrs = {"Host": f"127.0.0.1:{port()}"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = ctype
    try:
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
    finally:
        conn.close()


class Base(unittest.TestCase):
    def assertRefused(self, method, path, headers, body=None, secret: bytes | None = None):
        status, hdrs, data = raw(method, path, headers, body)
        self.assertEqual(status, 403, (method, path, headers, data[:200]))
        self.assertNotEqual(hdrs.get("access-control-allow-origin"), "*", (method, path))
        if secret is not None:
            self.assertNotIn(secret, data)


class Item001_0_CoreCors(Base):
    def test_core_get_routes_refuse_other_sites_and_send_no_wildcard(self):
        status, _, data = raw("GET", "/api/inbox?limit=1")
        mail_id = json.loads(data)["emails"][0]["id"]
        for path in ("/api/inbox", "/api/drafts", "/api/v1/context", "/api/thread/" + mail_id):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)

    def test_dns_rebinding_host_is_refused(self):
        self.assertRefused("GET", "/api/inbox", {"Host": f"evil.example:{port()}"})
        self.assertRefused("POST", "/api/read", {"Host": f"evil.example:{port()}"}, {"id": "x"})

    def test_own_ui_still_works_and_gets_no_wildcard(self):
        own = {"Origin": f"http://127.0.0.1:{port()}", "Sec-Fetch-Site": "same-origin"}
        for headers in ({}, {"Sec-Fetch-Site": "same-origin"}, own,
                        {"Host": f"localhost:{port()}", "Origin": f"http://localhost:{port()}"}):
            status, hdrs, data = raw("GET", "/api/inbox", headers)
            self.assertEqual(status, 200, headers)
            self.assertIn("emails", json.loads(data))
            self.assertNotIn("access-control-allow-origin", hdrs)
        status, _, _ = raw("POST", "/api/read", own, {"id": "nope", "unread": False}, "application/json")
        self.assertEqual(status, 200)
        # Opening the app from a link on another page (top-level navigation) still loads the UI shell.
        status, _, _ = raw("GET", "/", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
        self.assertEqual(status, 200)


class Item001_1_FeatureCors(Base):
    def test_feature_get_routes_refuse_other_sites(self):
        for path in ("/api/search?q=a", "/api/mailops/item?id=x", "/api/contacts", "/api/compose/drafts",
                     "/api/cal/events"):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)

    def test_feature_get_own_ui_has_no_wildcard(self):
        status, hdrs, _ = raw("GET", "/api/contacts", {"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", hdrs)


class Item001_2_AgentRun(Base):
    def setUp(self):
        self.marker = srv.ROOT / "fake-cli-ran"
        self.marker.unlink(missing_ok=True)
        script = f"import pathlib,sys; sys.stdin.read(); pathlib.Path({str(self.marker)!r}).write_text('ran'); print('FAKE')"
        AGENT_PATH.write_text(json.dumps({"driver": "local", "cli": {"command": [sys.executable, "-c", script]}}))
        self.addCleanup(AGENT_PATH.unlink, missing_ok=True)
        self.addCleanup(self.marker.unlink, missing_ok=True)

    def test_cross_site_text_plain_post_is_refused(self):
        self.assertRefused("POST", "/api/v1/agent/run", {"Origin": EVIL}, {"driver": "cli", "ask": "x"})
        self.assertFalse(self.marker.exists())

    def test_request_cannot_override_configured_driver(self):
        status, _, data = raw("POST", "/api/v1/agent/run", {}, {"driver": "cli", "ask": "hello"}, "application/json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["driver"], "local")
        self.assertFalse(self.marker.exists(), "a request body must not start the CLI when agent.json says local")


class Item001_3_SkillTraversal(Base):
    def test_skill_slug_cannot_leave_skills_dir(self):
        secret = srv.ROOT / "vault" / "secret-note.md"
        secret.write_text("TOP-SECRET-NOTE-1151223")
        self.addCleanup(secret.unlink, missing_ok=True)
        for slug in ("../vault/secret-note", str(secret)[:-3]):
            status, _, data = raw("GET", "/api/v1/context?skill=" + slug.replace("/", "%2F"))
            self.assertEqual(status, 200)
            self.assertNotIn(b"TOP-SECRET-NOTE-1151223", data, slug)

    def test_real_skill_still_loads(self):
        import agent_bridge
        slug = agent_bridge.list_skills()[0]["slug"]
        self.assertTrue(agent_bridge.skill_body(slug))


class Item002_0_CacheClear(Base):
    def test_cross_site_cache_clear_is_refused(self):
        self.addCleanup(srv.reseed)
        before = srv.yhbmail.counts()
        self.assertRefused("POST", "/api/cache/clear", {"Origin": EVIL}, {})
        self.assertEqual(srv.yhbmail.counts(), before)


class Item003_0_CalendarWrites(Base):
    def test_cross_site_calendar_writes_are_refused(self):
        for path, body in (("/api/cal/event/delete", {"id": "local:1"}), ("/api/cal/feed/delete", {"id": 1}),
                           ("/api/cal/event", {"title": "fake"}), ("/api/cal/import", {"ics": ""}),
                           ("/api/cal/settings", {}), ("/api/cal/rsvp", {})):
            self.assertRefused("POST", path, {"Origin": EVIL}, body)


class Item003_1_CalendarReads(Base):
    def test_cross_site_calendar_reads_are_refused(self):
        for path in ("/api/cal/feeds", "/api/cal/view", "/api/cal/invites"):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)


class Item005_0_BrainFix(Base):
    def test_cross_site_brain_fix_is_refused(self):
        self.assertRefused("POST", "/api/brain/fix", {"Origin": EVIL}, {"section": "tone", "key": "formality", "value": "casual"})
        self.assertRefused("POST", "/api/brain/fix/reset", {"Origin": EVIL}, {"all": True})


class Item006_0_MailopsReads(Base):
    def test_cross_site_mailops_reads_are_refused(self):
        for path in ("/api/mailops/list", "/api/mailops/item?id=x", "/mailops/print?id=x", "/api/mailops/accounts"):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)
        self.assertRefused("POST", "/api/mailops/translate", {"Origin": EVIL}, {"id": "x"})


class Item006_2_OutboxList(Base):
    def setUp(self):
        ou.outbox.stop_ticker()
        ou.reset()
        self.addCleanup(ou.reset)

    def test_outbox_list_tool_returns_no_body_text(self):
        draft = ou.make_draft(text="Hidden body line 1151223", bcc="hidden-bcc@example.com")
        out, status = ou.outbox.prepare({"draft_id": draft}, "en")
        self.assertEqual(status, 201, out)
        status, _, data = raw("POST", "/api/v1/tools/outbox_list", {}, {"state": "all"}, "application/json")
        self.assertEqual(status, 200)
        items = json.loads(data)["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["subject"], "Design review notes")
        self.assertNotIn(b"Hidden body line 1151223", data)
        self.assertNotIn(b"hidden-bcc@example.com", data)

    def test_tools_route_refuses_other_sites(self):
        self.assertRefused("POST", "/api/v1/tools/outbox_list", {"Origin": EVIL}, {})


class Item007_0_OvernightReads(Base):
    def test_cross_site_overnight_and_providers_are_refused(self):
        for path in ("/api/overnight/latest", "/api/overnight/run/1", "/api/providers"):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)
        self.assertRefused("POST", "/api/rules/run", {"Origin": EVIL}, {"dry_run": True})


class Item007_1_RulesRegex(Base):
    def test_cross_site_dry_run_with_own_regex_is_refused(self):
        doc = {"rules": [{"id": "x", "name": "x", "match": "all",
                          "conditions": [{"field": "subject", "op": "regex", "value": "(a+)+$"}],
                          "actions": [{"type": "mark_read"}]}]}
        self.assertRefused("POST", "/api/rules/run", {"Origin": EVIL}, {"dry_run": True, "doc": doc})


class Item009_0_TriageReads(Base):
    def test_cross_site_triage_reads_are_refused(self):
        for path in ("/api/triage", "/api/triage/item/x", "/api/triage/digest", "/api/triage/history"):
            self.assertRefused("GET", path, CROSS)
            self.assertRefused("GET", path, CROSS_GET)


class Item009_1_TriageWrites(Base):
    def test_cross_site_triage_writes_are_refused(self):
        for path, body in (("/api/triage/summarize", {}), ("/api/triage/tasks", {"text": "fake"}),
                           ("/api/triage/tasks/update", {"id": 1, "status": "done"}),
                           ("/api/triage/history", {"event": "opened"})):
            self.assertRefused("POST", path, {"Origin": EVIL}, body)


if __name__ == "__main__":
    unittest.main()


def test_default_cli_command_runs_without_tools(monkeypatch):
    """Mail text reaches the CLI agent, so the default command must switch off tools and MCP."""
    import subprocess
    from server import agent_bridge as bridge
    seen = []
    monkeypatch.setattr(bridge.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, "ok", ""))
    assert bridge._cli({"ask": "x"}, {}) == "ok"
    assert seen[0][seen[0].index("--tools") + 1] == ""
    assert "--strict-mcp-config" in seen[0]
    bridge._cli({"ask": "x"}, {"cli": {"command": ["my-agent"]}})
    assert seen[1] == ["my-agent"]
