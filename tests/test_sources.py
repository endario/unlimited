"""Local sources, discovery and last-good retention. No network, no keychain."""

from __future__ import annotations

import base64
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from contextlib import redirect_stdout
from unittest import mock

from unlimited import cache, cli
from unlimited.adapters import anthropic, commandcode, deepseek, kimi, neuralwatt, opencode, openai, xai, zai
from unlimited.credential import Credential, EnvKeys, account_of, env_value
from unlimited.transport import Answer

import scratch

NOW = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
PERSON = "11111111-2222-3333-4444-555555555555"
ORG = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
ORG2 = "ffffffff-8888-7777-6666-555555555555"
# A Claude account is a person in an org: limits belong to the org (design: 2mw2lt
# documentation/accounts/anthropic-org-accounts-design.md).
UUID = f"{PERSON}_{ORG}"
RL = {"five_hour": {"used_percentage": 23.5, "resets_at": int((NOW + timedelta(hours=2)).timestamp())},
      "seven_day": {"used_percentage": 41.2, "resets_at": int((NOW + timedelta(days=2)).timestamp())}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(scratch.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        p = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.tmp / "cache"), "HOME": str(self.home),
                                          **dict.fromkeys(anthropic.OVERRIDES, ""),
                                          "CLAUDE_GLM_ENV": "", "GLM_API_KEY": "",
                                          "CLAUDE_KIMI_ENV": "", "KIMI_API_KEY": "", "CLAUDE_DS_ENV": "", "DEEPSEEK_API_KEY": "", "COMMAND_CODE_API_KEY": "",
                                          "FY_API_KEY": ""})
        p.start()
        self.addCleanup(p.stop)
        self.calls = []

    def signed_in(self, name: str, person: str = PERSON, org: str | None = ORG) -> Path:
        d = self.home / name
        d.mkdir()
        account = {"accountUuid": person, **({"organizationUuid": org} if org else {})}
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": account}))
        return d

    def up(self, answer: Answer):
        def get(url, headers, now):
            self.calls.append(url)
            return answer
        return get


class Statusline(Base):
    def claude(self):
        return SimpleNamespace(VENDOR="anthropic", local=anthropic.local, read=anthropic.read,
                               discover=lambda: [Credential(UUID, {"token": "t", "expires": None})])

    def test_a_capture_reusing_a_readable_tmp_is_private(self):
        d = self.signed_in(".claude-account2")
        path = anthropic.capture_dir() / f"{UUID}.json"
        path.parent.mkdir(parents=True)
        tmp = path.parent / f".{UUID}.tmp"
        tmp.write_text("stale capture")
        tmp.chmod(0o644)
        self.assertEqual(tmp.stat().st_mode & 0o777, 0o644)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            got = anthropic.capture({"rate_limits": RL}, NOW)
        self.assertIsNotNone(got)
        body = json.loads(path.read_text())
        self.assertEqual(body, got)
        self.assertEqual((body["account"], body["source"], body["taken_at"]),
                         (UUID, "statusline", NOW.isoformat()))
        by = {l["name"]: l["used_at_least"] for l in body["limits"]}
        self.assertAlmostEqual(by["five_hour"], 0.235)
        self.assertAlmostEqual(by["seven_day"], 0.412)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_fresh_capture_answers_without_asking_anthropic(self):
        d = self.signed_in(".claude-account2")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            anthropic.capture({"rate_limits": RL}, NOW)
        got = cache.through(self.claude(), max_age=300, clock=lambda: NOW + timedelta(seconds=60),
                            get=self.up(Answer(None, 429, "http-429")))[0]
        self.assertEqual(self.calls, [], "the throttled endpoint must not be asked")
        self.assertEqual(got["source"], "statusline")
        by = {l["name"]: l["used_at_least"] for l in got["limits"]}
        self.assertAlmostEqual(by["five_hour"], 0.235)
        self.assertAlmostEqual(by["seven_day"], 0.412)

    def test_a_stale_capture_falls_back_to_the_api(self):
        d = self.signed_in(".claude-account2")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            anthropic.capture({"rate_limits": RL}, NOW)
        body = {"five_hour": {"utilization": 30, "resets_at": (NOW + timedelta(hours=2)).isoformat()}}
        got = cache.through(self.claude(), max_age=300, clock=lambda: NOW + timedelta(minutes=10),
                            get=self.up(Answer(body, 200, None)))[0]
        self.assertEqual((self.calls, got["source"]), ([anthropic.URL, anthropic.PROFILE_URL], "api"))

    def test_names_come_with_every_reading_whatever_answered_and_are_never_cached(self):
        d = self.signed_in(".claude-account2")
        claude = SimpleNamespace(**vars(self.claude()), names=anthropic.names)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            anthropic.capture({"rate_limits": RL}, NOW)
        body = {"five_hour": {"utilization": 30, "resets_at": (NOW + timedelta(hours=2)).isoformat()}}
        for label, at in (("statusline", 60), ("api", 600), ("cache hit", 660)):
            got = cache.through(claude, max_age=300, clock=lambda: NOW + timedelta(seconds=at),
                                get=self.up(Answer(body, 200, None)))[0]
            self.assertEqual(got["names"], ["account2"], label)
        self.assertNotIn("account2", (self.tmp / "cache" / "unlimited" / "anthropic.json").read_text())

    def test_a_limit_an_older_unlimited_cached_gets_its_role_on_the_way_out(self):
        # Every install on a machine shares one cache, and an older one writes limits with no role.
        old = [{k: v for k, v in l.items() if k not in ("role", "scope")}
               for l in anthropic.statusline_limits(RL, NOW)]
        cache.default_dir().mkdir(parents=True)
        (cache.default_dir() / "anthropic.json").write_text(json.dumps({"readings": [
            {"schema": 1, "vendor": "anthropic", "account": UUID, "taken_at": NOW.isoformat(), "source": "api",
             "status": "ok", "limits": old}], "history": {}}))
        got = cache.through(self.claude(), max_age=300, clock=lambda: NOW + timedelta(seconds=60),
                            get=self.up(Answer(None, 429, "http-429")))[0]
        self.assertEqual([(l["role"], l["scope"]) for l in got["limits"]], [("session", None), ("weekly", None)])

    def test_an_old_cached_codex_limit_is_named_by_codex_not_by_the_shared_names(self):
        old = [{k: v for k, v in l.items() if k not in ("role", "scope")} for l in openai.limits(
            {"rate_limit": {"primary_window": {"used_percent": 9, "limit_window_seconds": 18000,
                                               "reset_at": int((NOW + timedelta(hours=1)).timestamp())},
                            "secondary_window": {"used_percent": 9, "limit_window_seconds": 604800,
                                                 "reset_at": int((NOW + timedelta(days=1)).timestamp())}}}, NOW)]
        cache.default_dir().mkdir(parents=True)
        (cache.default_dir() / "openai.json").write_text(json.dumps({"readings": [
            {"schema": 1, "vendor": "openai", "account": "a", "taken_at": NOW.isoformat(), "source": "api",
             "status": "ok", "limits": old}], "history": {}}))
        codex = SimpleNamespace(VENDOR="openai", read=None, role=openai.role,
                                discover=lambda: [Credential("a", {})])
        got = cache.through(codex, max_age=300, clock=lambda: NOW + timedelta(seconds=60), get=None)[0]
        self.assertEqual([l["role"] for l in got["limits"]], ["session", "weekly"])

    def test_a_session_spending_a_token_from_its_environment_is_not_labelled_with_its_directory(self):
        # The directory says who signed in there; a token in the environment says who is spending.
        # Labelled by the directory, one account's windows were filed under another's.
        d = self.signed_in(".claude-account3")
        for var in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d), var: "x"}):
                self.assertIsNone(anthropic.capture({"rate_limits": RL}, NOW))
        self.assertEqual(anthropic.local(NOW), [])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d), "CLAUDE_CODE_OAUTH_TOKEN": ""}):
            self.assertIsNotNone(anthropic.capture({"rate_limits": RL}, NOW), "an empty variable overrides nothing")

    def test_capture_without_rate_limits_writes_nothing_and_the_cli_stays_silent(self):
        d = self.signed_in(".claude-account2")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}), \
             mock.patch("sys.stdin", io.StringIO(json.dumps({"model": {}}))), \
             mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["capture", "claude-statusline"]), 0)
            with mock.patch("sys.stdin", io.StringIO("not json")):
                self.assertEqual(cli.main(["capture", "claude-statusline"]), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(anthropic.local(NOW), [])


class Discovery(Base):
    def test_a_directory_the_caller_names_to_skip_is_never_discovered_listed_or_read(self):
        self.signed_in(".claude-account1")
        skipped = self.signed_in(".claude-account2", person="99999999-0000-0000-0000-000000000000")
        (self.home / ".claude-link").symlink_to(skipped)
        self.signed_in(".claude-account20")  # skipping .claude-account2 is no prefix match
        asked = []
        with mock.patch.dict(os.environ, {"UNLIMITED_SKIP_DIRS": os.pathsep.join(["", str(skipped), "/nowhere"])}), \
                mock.patch.object(anthropic, "_oauth", lambda d: asked.append(d.name) or [{"accessToken": "t", "expiresAt": 1}]):
            creds = anthropic.discover()
            self.assertEqual([c.account for c in creds], [UUID])
            self.assertEqual(anthropic.names(), {UUID: ["account1", "account20"]})
            self.assertEqual(anthropic.person_names(), {PERSON: ["account1", "account20"]})
            creds[0].secret["token"]
        self.assertEqual(asked, [".claude-account1", ".claude-account20"])

    def test_one_credential_per_account_preferring_an_unexpired_token_and_skipping_unsigned_dirs(self):
        self.signed_in(".claude-a")
        self.signed_in(".claude-b")
        (self.home / ".claude-glm").mkdir()  # a wrapper dir: copied token, no oauthAccount
        live = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)
        recs = {".claude-a": [{"accessToken": "old", "expiresAt": 1}],
                ".claude-b": [{"accessToken": "new", "expiresAt": live}],
                ".claude-glm": [{"accessToken": "glm", "expiresAt": live}]}
        with mock.patch.object(anthropic, "_oauth", lambda d: recs.get(d.name, [])):
            creds = anthropic.discover()
            self.assertEqual([(c.account, c.secret["token"]) for c in creds], [(UUID, "new")])

    def test_one_person_in_two_orgs_is_two_accounts_each_read_on_its_own_token(self):
        self.signed_in(".claude-account4", org=ORG)
        self.signed_in(".claude-account5", org=ORG2)
        live = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)
        recs = {".claude-account4": [{"accessToken": "pro", "expiresAt": live}],
                ".claude-account5": [{"accessToken": "team", "expiresAt": live}]}
        with mock.patch.object(anthropic, "_oauth", lambda d: recs.get(d.name, [])):
            creds = anthropic.discover()
            self.assertEqual([(c.account, c.secret["token"]) for c in creds],
                             [(f"{PERSON}_{ORG}", "pro"), (f"{PERSON}_{ORG2}", "team")])
            self.assertEqual(anthropic.names(), {f"{PERSON}_{ORG}": ["account4"],
                                                 f"{PERSON}_{ORG2}": ["account5"]})
            self.assertEqual(anthropic.person_names(), {PERSON: ["account4", "account5"]})

    def test_a_directory_follows_the_org_it_is_signed_in_to_and_one_with_no_org_is_no_account(self):
        d = self.signed_in(".claude-a", org=ORG)
        self.assertEqual(anthropic.account_of(d), f"{PERSON}_{ORG}")
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": PERSON, "organizationUuid": ORG2}}))
        self.assertEqual(anthropic.account_of(d), f"{PERSON}_{ORG2}")
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": PERSON}}))
        self.assertIsNone(anthropic.account_of(d), "a bare person uuid is never an account")
        self.assertEqual(anthropic.discover(), [])

    def test_the_default_directory_is_not_completed_from_the_home_file_with_another_login(self):
        d = self.home / ".claude"
        d.mkdir()
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": PERSON}}))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": "someone-else", "organizationUuid": ORG2}}))
        self.assertIsNone(anthropic.account_of(d), "the directory's own sign-in names no org")
        (d / ".claude.json").write_text("{}")
        self.assertEqual(anthropic.account_of(d), f"someone-else_{ORG2}", "a file naming nobody defers")

    def test_the_unnamed_keychain_item_is_the_default_directorys_only_when_the_home_file_names_its_account(self):
        d = self.home / ".claude"
        d.mkdir()
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": PERSON, "organizationUuid": ORG}}))
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": PERSON, "organizationUuid": ORG2}}))
        self.assertEqual(len(anthropic._services(d)), 1, "another org's token is not this account's")
        (self.home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"accountUuid": PERSON, "organizationUuid": ORG}}))
        self.assertEqual(len(anthropic._services(d)), 2)
        (self.home / ".claude.json").unlink()
        self.assertEqual(len(anthropic._services(d)), 1)

    def test_a_sign_in_with_no_org_captures_nothing(self):
        d = self.signed_in(".claude-a", org=None)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            self.assertIsNone(anthropic.capture({"rate_limits": RL}, NOW))
        self.assertEqual(anthropic.local(NOW), [])

    def test_the_keychain_is_read_only_when_a_read_is_due(self):
        # `security` runs once per keychain item; on every cache hit it was pure cost.
        self.signed_in(".claude-a")
        seen = []
        live = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp() * 1000)
        body = {"five_hour": {"utilization": 30, "resets_at": (NOW + timedelta(hours=2)).isoformat()}}
        with mock.patch.object(anthropic, "_oauth", lambda d: seen.append(d.name) or
                               [{"accessToken": "t", "expiresAt": live}]):
            cache.through(anthropic, max_age=300, clock=lambda: NOW, get=self.up(Answer(body, 200, None)))
            self.assertEqual(len(seen), 1, "the first read needs the token")
            cache.through(anthropic, max_age=300, clock=lambda: NOW + timedelta(seconds=60),
                          get=self.up(Answer(body, 200, None)))
        self.assertEqual(len(seen), 1, "a cache hit must not read the keychain")

    def test_session_window_usage_reset_and_lock_are_read(self):
        body = {"five_hour": {"utilization": 43.0, "resets_at": (NOW + timedelta(hours=2)).isoformat(),
                              "locked_reason": None},
                "seven_day": {"utilization": 100.0, "resets_at": (NOW + timedelta(hours=9)).isoformat(),
                              "locked_reason": "weekly_limit"}}
        got = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW, self.up(Answer(body, 200, None)))
        by = {l["name"]: l for l in got["limits"]}
        self.assertEqual((by["five_hour"]["used_at_least"], by["five_hour"]["resets_at"], by["five_hour"]["held"]),
                         (0.43, (NOW + timedelta(hours=2)).isoformat(), False))
        self.assertEqual((by["seven_day"]["held"], by["seven_day"]["held_why"]), (True, "weekly_limit"))

    def test_the_plan_is_the_organisations_current_tier_and_its_absence_costs_only_the_plan(self):
        usage = {"five_hour": {"utilization": 10.0, "resets_at": (NOW + timedelta(hours=2)).isoformat()}}

        def get(url, headers, now):
            if url == anthropic.PROFILE_URL:
                return Answer({"organization": {"rate_limit_tier": "default_claude_max_5x"}}, 200, None)
            return Answer(usage, 200, None)
        cred = Credential(UUID, {"token": "t", "expires": None})
        self.assertEqual(anthropic.read(cred, NOW, get)["plan"], "default_claude_max_5x")
        self.assertIsNone(anthropic.read(cred, NOW, get)["organization_type"], "the profile named none")
        down = anthropic.read(cred, NOW, lambda u, h, n: Answer(usage, 200, None) if u == anthropic.URL
                              else Answer(None, 403, "http-403"))
        self.assertEqual((down["status"], down["plan"]), ("ok", None))

    SPEND = {"used": {"amount_minor": 15062, "currency": "SGD", "exponent": 2},
             "limit": {"amount_minor": 15000, "currency": "SGD", "exponent": 2},
             "balance": {"amount_minor": 4050, "currency": "SGD", "exponent": 2},
             "enabled": False, "disabled_reason": "org_level_disabled_until", "severity": "critical",
             "can_purchase_credits": False}

    def test_spend_past_the_windows_is_read_as_credits_in_major_units(self):
        body = {"five_hour": {"utilization": 100.0, "resets_at": (NOW + timedelta(hours=2)).isoformat()},
                "extra_usage": {"utilization": 100.0, "is_enabled": False}, "spend": self.SPEND}
        got = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW, self.up(Answer(body, 200, None)))
        self.assertEqual(got["credits"], {
            "taken_at": NOW.isoformat(), "enabled": False, "used": 150.62, "limit": 150.0, "balance": 40.5,
            "currency": "SGD", "severity": "critical", "disabled_reason": "org_level_disabled_until",
            "can_purchase": False, "expires_at": None})
        self.assertEqual([l["name"] for l in got["limits"] if l["name"] == "extra_usage"], [],
                         "spend is not a window; it must not also appear as a limit with no figure")

    def test_an_account_that_never_enabled_credits_has_none_to_spend_and_says_so(self):
        body = {"spend": {"used": {"amount_minor": 0, "currency": "USD", "exponent": 2}, "limit": None,
                          "balance": None, "enabled": False, "disabled_reason": None}}
        c = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW,
                           self.up(Answer(body, 200, None)))["credits"]
        self.assertEqual((c["enabled"], c["used"], c["limit"], c["balance"]), (False, 0.0, None, None))

    def test_a_reply_without_a_readable_spend_has_no_credits_rather_than_a_guess(self):
        for spend in (None, {}, {"enabled": "yes"}, []):
            got = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW,
                                 self.up(Answer({"spend": spend}, 200, None)))
            self.assertIsNone(got["credits"], spend)
        odd = dict(self.SPEND, used={"amount_minor": "15062", "currency": "SGD", "exponent": 2})
        c = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW,
                           self.up(Answer({"spend": odd}, 200, None)))["credits"]
        self.assertIsNone(c["used"], "a malformed amount is unknown, not zero")

    def test_a_fresh_capture_keeps_the_credits_the_api_named_with_their_own_age(self):
        d = self.signed_in(".claude-account2")
        claude = SimpleNamespace(VENDOR="anthropic", local=anthropic.local, read=anthropic.read,
                                 discover=lambda: [Credential(UUID, {"token": "t", "expires": None})])
        get = lambda url, headers, now: Answer({"spend": self.SPEND}, 200, None)
        cache.through(claude, max_age=300, clock=lambda: NOW, get=get)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            anthropic.capture({"rate_limits": RL}, NOW + timedelta(seconds=30))
        got = cache.through(claude, max_age=300, clock=lambda: NOW + timedelta(seconds=40), get=get)[0]
        self.assertEqual((got["source"], got["credits"]["used"], got["credits"]["taken_at"]),
                         ("statusline", 150.62, NOW.isoformat()))

    def test_an_empty_limits_list_is_the_accounts_word_that_nothing_holds_it(self):
        cred = Credential(UUID, {"token": "t", "expires": None})
        said = anthropic.read(cred, NOW, self.up(Answer({"limits": []}, 200, None)))
        silent = anthropic.read(cred, NOW, self.up(Answer({}, 200, None)))
        self.assertEqual([(l["name"], l["held"], l["kind"]) for l in said["limits"]], [("limits:none", False, "none")])
        self.assertEqual(silent["limits"], [])

    def test_a_fresh_capture_keeps_the_plan_the_api_named(self):
        d = self.signed_in(".claude-account2")
        claude = SimpleNamespace(VENDOR="anthropic", local=anthropic.local, read=anthropic.read,
                                 discover=lambda: [Credential(UUID, {"token": "t", "expires": None})])
        def get(url, headers, now):
            return Answer({"organization": {"rate_limit_tier": "default_claude_max_5x",
                                            "organization_type": "claude_team"}} if url == anthropic.PROFILE_URL
                          else {"five_hour": {"utilization": 1, "resets_at": (NOW + timedelta(hours=1)).isoformat()}}, 200, None)
        cache.through(claude, max_age=300, clock=lambda: NOW, get=get)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(d)}):
            anthropic.capture({"rate_limits": RL}, NOW + timedelta(seconds=30))
        got = cache.through(claude, max_age=300, clock=lambda: NOW + timedelta(seconds=40), get=get)[0]
        self.assertEqual((got["source"], got["plan"], got["organization_type"]),
                         ("statusline", "default_claude_max_5x", "claude_team"))

    def test_the_organisation_type_tells_a_personal_plan_from_a_team_seat(self):
        usage = {"five_hour": {"utilization": 10.0, "resets_at": (NOW + timedelta(hours=2)).isoformat()}}
        cred = Credential(UUID, {"token": "t", "expires": None})
        for kind in ("claude_pro", "claude_team"):
            get = lambda url, h, n, kind=kind: (Answer({"organization": {"organization_type": kind}}, 200, None)
                                                if url == anthropic.PROFILE_URL else Answer(usage, 200, None))
            self.assertEqual(anthropic.read(cred, NOW, get)["organization_type"], kind)

    def test_the_accounts_own_severity_is_kept_verbatim(self):
        body = {"limits": [
            {"kind": "session", "group": "session", "percent": 44, "severity": "warning",
             "resets_at": (NOW + timedelta(hours=2)).isoformat(), "scope": None, "is_active": True},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 0, "severity": "normal",
             "resets_at": (NOW + timedelta(days=2)).isoformat(),
             "scope": {"model": {"id": None, "display_name": "Fable"}}, "is_active": False}]}
        got = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW, self.up(Answer(body, 200, None)))
        by = {l["name"]: l for l in got["limits"]}
        self.assertEqual({k: (v["window_minutes"], v["severity"], v["active"]) for k, v in by.items()},
                         {"limits:session": (300, "warning", True),
                          "limits:weekly_scoped:Fable": (10080, "normal", False)})
        self.assertIsNone(by["limits:session"]["held"], "severity is the vendor's word; no threshold here")
        bare = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW, self.up(Answer(
            {"limits": [{"kind": "weekly_all", "percent": 88, "severity": "warning", "is_active": True}]}, 200, None)))
        self.assertAlmostEqual(bare["limits"][0]["used_at_least"], 0.88, msg="no reset is not a passed reset")

    def test_an_unstarted_session_window_is_zero_not_unknown(self):
        body = {"five_hour": {"utilization": 0.0, "resets_at": None}}
        got = anthropic.read(Credential(UUID, {"token": "t", "expires": None}), NOW, self.up(Answer(body, 200, None)))
        from unlimited.schema import settled
        l = settled(got, NOW + timedelta(days=1))["limits"][0]
        self.assertEqual((l["used_at_least"], l["resets_at"]), (0.0, None))

    def test_an_expired_token_is_not_sent(self):
        got = anthropic.read(Credential(UUID, {"token": "t", "expires": 1}), NOW,
                             self.up(Answer({}, 200, None)))
        self.assertEqual((got["status"], got["why"], self.calls), ("unread", "credential-expired", []))

    def test_an_account_with_no_oauth_record_reads_as_no_credential(self):
        self.signed_in(".claude-a")
        with mock.patch.object(anthropic, "_oauth", lambda d: []):
            [cred] = anthropic.discover()
            got = anthropic.read(cred, NOW, self.up(Answer({}, 200, None)))
        self.assertEqual((got["status"], got["why"], self.calls), ("unread", "no-credential", []))

    def test_a_tombstoned_account_reads_as_signed_out_not_as_no_credential(self):
        self.signed_in(".claude-a")
        tombstone = [{"accessToken": "", "refreshToken": "", "expiresAt": 0}]
        with mock.patch.object(anthropic, "_oauth", lambda d: tombstone):
            [cred] = anthropic.discover()
            got = anthropic.read(cred, NOW, self.up(Answer({}, 200, None)))
        self.assertEqual((got["status"], got["why"], self.calls), ("unread", "signed-out", []))


class OpenCodeGo(Base):
    BODY = {"usage": {
        "rolling": {"status": "ok", "percent": 37, "resetsAt": (NOW + timedelta(hours=2)).isoformat()},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": (NOW + timedelta(days=2)).isoformat()},
        "monthly": {"status": "ok", "percent": 61, "resetsAt": (NOW + timedelta(days=20)).isoformat()}}}

    def test_three_windows_with_usage_reset_and_the_vendors_hold(self):
        got = opencode.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(self.BODY, 200, None)))
        by = {l["name"]: (l["window_minutes"], l["used_at_least"], l["held"]) for l in got["limits"]}
        self.assertEqual(by, {"five_hour": (300, 0.37, False), "seven_day": (10080, 1.0, True),
                              "month": (43200, 0.61, False)})
        self.assertEqual(got["limits"][0]["resets_at"], (NOW + timedelta(hours=2)).isoformat())

    def test_a_key_without_go_is_no_subscription_not_a_refusal(self):
        got = opencode.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(None, 403, "http-403")))
        self.assertEqual((got["status"], got["why"]), ("unread", "no-subscription"))

    def test_go_models_read_lists_the_plans_routes_dispatchable(self):
        got = opencode.models(Credential("a", {"key": "k"}), NOW,
                              self.up(Answer({"data": [{"id": "gpt-6-luna"}, {"id": "minimax-m3"},
                                                       {"id": "space-bunny"}]}, 200, None)))
        self.assertEqual(got["status"], "ok")
        self.assertEqual([r["id"] for r in got["routes"]],
                         ["gpt-6-luna", "minimax-m3", "space-bunny"])
        self.assertTrue(all(r["dispatchable"] for r in got["routes"]))

    def test_go_models_read_without_a_subscription_is_unread_not_refused(self):
        got = opencode.models(Credential("a", {"key": "k"}), NOW, self.up(Answer(None, 403, "http-403")))
        self.assertEqual((got["status"], got["why"], got["routes"]), ("unread", "no-subscription", []))

    def test_two_accounts_models_reads_union_in_the_caller(self):
        # Offering existence is vendor-level: each account's read names its own plan's routes.
        a = opencode.models(Credential("acct-1", {"key": "k1"}), NOW,
                            self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None)))
        b = opencode.models(Credential("acct-2", {"key": "k2"}), NOW,
                            self.up(Answer({"data": [{"id": "minimax-m3"}]}, 200, None)))
        self.assertEqual({r["id"] for got in (a, b) for r in got["routes"]}, {"glm-5.3", "minimax-m3"})


    def test_the_go_key_is_found_in_opencodes_auth_file_and_never_shown(self):
        d = self.tmp / "data" / "opencode"
        d.mkdir(parents=True)
        (d / "auth.json").write_text(json.dumps({"openai": {"type": "oauth", "access": "x"},
                                                 "opencode-go": {"type": "api", "key": "go-secret"}}))
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}):
            (c,) = opencode.discover()
        self.assertEqual(c.secret["key"], "go-secret")
        self.assertNotIn("go-secret", repr(c) + c.account)

    def test_a_second_isolated_identity_is_a_second_go_account(self):
        default = self.tmp / "data" / "opencode"
        default.mkdir(parents=True)
        (default / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "key-one"}}))
        second = self.home / ".opencode-2" / "opencode"
        second.mkdir(parents=True)
        (second / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "key-two"}}))
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}):
            got = opencode.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["key-one", "key-two"])
        self.assertEqual({c.account for c in got}, {opencode.account_of("key-one"), opencode.account_of("key-two")})

    def test_a_key_in_the_environment_is_not_an_account(self):
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data"),
                                          "OPENCODE_API_KEY": "env-one", "OPENCODE_2_API_KEY": "env-two"}):
            self.assertEqual(opencode.discover(), [])

    def test_slots_sort_numerically_past_nine_and_a_renamed_slot_is_ignored(self):
        for name in (".opencode-2", ".opencode-10", ".opencode-old"):
            (self.home / name).mkdir()
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.tmp / "data")}):
            got = opencode.data_homes()
        self.assertEqual([p.name for p in got[1:]], [".opencode-2", ".opencode-10"])

    def test_xdg_data_home_pointed_at_a_slot_is_not_listed_twice(self):
        slot = self.home / ".opencode-2"
        slot.mkdir()
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(slot)}):
            got = opencode.data_homes()
        self.assertEqual(got, [slot])


class Grok(Base):
    BODY = {"config": {"currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY",
                                         "start": (NOW - timedelta(days=2)).isoformat(),
                                         "end": (NOW + timedelta(days=5)).isoformat()},
                       "creditUsagePercent": 28.0}}

    def test_the_weekly_period_with_usage_and_reset(self):
        got = xai.read(Credential("u", {"key": "k", "expires": None}), NOW, self.up(Answer(self.BODY, 200, None)))
        (l,) = got["limits"]
        self.assertEqual((l["name"], l["window_minutes"], l["used_at_least"], l["resets_at"]),
                         ("seven_day", 10080, 0.28, (NOW + timedelta(days=5)).isoformat()))

    def test_the_plan_is_the_tier_grok_names(self):
        def get(url, headers, now):
            self.calls.append(url)
            return Answer({"subscription_tier_display": "SuperGrok"} if url == xai.SETTINGS_URL else self.BODY, 200, None)
        got = xai.read(Credential("u", {"key": "k", "expires": None}), NOW, get)
        self.assertEqual(got["plan"], "SuperGrok")

    def test_an_expired_grok_token_is_not_sent(self):
        got = xai.read(Credential("u", {"key": "k", "expires": (NOW - timedelta(minutes=1)).isoformat()}),
                       NOW, self.up(Answer(self.BODY, 200, None)))
        self.assertEqual((got["why"], self.calls), ("credential-expired", []))

    EXPIRED = {"key": "old", "expires": (NOW - timedelta(minutes=1)).isoformat(), "refresh": "r", "client": "c"}

    def grok(self, token: Answer):
        def get(url, headers, now, data=None):
            self.calls.append((url, headers.get("Authorization"), data))
            return token if url == xai.TOKEN_URL else Answer(self.BODY, 200, None)
        return get

    def test_a_renewed_token_reusing_a_readable_tmp_is_private(self):
        path = xai._token_file()
        path.parent.mkdir(parents=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("stale token")
        tmp.chmod(0o644)
        self.assertEqual(tmp.stat().st_mode & 0o777, 0o644)
        get = self.grok(Answer({"access_token": "new", "expires_in": 21600}, 200, None))
        got = xai.read(Credential("u", self.EXPIRED), NOW, get)
        self.assertEqual(got["status"], "ok")
        self.assertEqual(json.loads(path.read_text()),
                         {"u": {"key": "new", "expires": "2026-09-19T18:00:00+00:00"}})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_an_expired_token_is_renewed_and_the_renewal_reused_until_it_expires(self):
        get = self.grok(Answer({"access_token": "new", "expires_in": 21600}, 200, None))
        got = xai.read(Credential("u", self.EXPIRED), NOW, get)
        self.assertEqual(got["status"], "ok")
        self.assertEqual(self.calls[0][0], xai.TOKEN_URL)
        self.assertIn(b"refresh_token=r", self.calls[0][2])
        self.assertEqual(self.calls[1][1], "Bearer new")
        # Held for the next process, readable by the owner only; auth.json is the Grok CLI's.
        self.assertEqual(xai._token_file().stat().st_mode & 0o777, 0o600)
        self.calls.clear()
        xai.read(Credential("u", self.EXPIRED), NOW + timedelta(hours=5), get)
        self.assertNotIn(xai.TOKEN_URL, [c[0] for c in self.calls])
        self.calls.clear()
        xai.read(Credential("u", self.EXPIRED), NOW + timedelta(hours=6), get)
        self.assertEqual(self.calls[0][0], xai.TOKEN_URL)

    def test_a_refused_refresh_token_reads_as_expired(self):
        got = xai.read(Credential("u", self.EXPIRED), NOW, self.grok(Answer(None, 400, "http-400")))
        self.assertEqual((got["status"], got["why"]), ("unread", "credential-expired"))
        self.assertEqual(len(self.calls), 1)

    def test_an_unreachable_token_endpoint_is_a_transient_failure(self):
        got = xai.read(Credential("u", self.EXPIRED), NOW, self.grok(Answer(None, None, "unreachable")))
        self.assertEqual(got["why"], "unreachable")
        self.assertFalse(xai._token_file().exists())


class Neuralwatt(Base):
    PAYG = {"snapshot_at": "2026-09-19T11:59:00Z",
            "balance": {"credits_remaining_usd": 17.38, "total_credits_usd": 21.0, "credits_used_usd": 3.62},
            "limits": {"overage_limit_usd": None, "rate_limit_tier": "basic"},
            "subscription": None, "key": {"name": "k", "allowance": None}}
    SUB = dict(PAYG, subscription={"plan": "standard", "status": "active",
                                   "current_period_start": "2026-09-11T05:00:00Z",
                                   "current_period_end": "2026-10-11T05:00:00Z",
                                   "kwh_included": 20.0, "kwh_used": 5.0, "in_overage": False},
               key={"allowance": {"limit_usd": 10.0, "period": "weekly", "spent_usd": 10.0, "blocked": True}})

    def test_a_pay_as_you_go_account_reads_as_its_balance_alone(self):
        got = neuralwatt.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(self.PAYG, 200, None)))
        self.assertEqual((got["status"], got["limits"], got["plan"]), ("ok", [], None))
        c = got["credits"]
        self.assertEqual((c["balance"], c["used"], c["limit"], c["currency"], c["enabled"]),
                         (17.38, 3.62, 21.0, "USD", True))

    def test_the_energy_allowance_is_the_month_and_a_blocked_key_is_held(self):
        got = neuralwatt.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(self.SUB, 200, None)))
        month, key = got["limits"]
        self.assertEqual((month["role"], month["used_at_least"], month["resets_at"], month["held"]),
                         ("month", 0.25, "2026-10-11T05:00:00+00:00", False))
        self.assertEqual((key["role"], key["window_minutes"], key["used_at_least"], key["held"]),
                         ("extra", 10080, 1.0, True))
        self.assertEqual(got["plan"], "standard")

    def test_every_env_file_and_the_environment_is_an_account_once(self):
        (self.home / ".config").mkdir()
        (self.home / ".config" / "neuralwatt.env").write_text('export NEURALWATT_API_KEY="sk-one"\n')
        (self.home / ".config" / "neuralwatt-2.env").write_text("NEURALWATT_API_KEY=sk-two\n")
        with mock.patch.dict(os.environ, {"NEURALWATT_API_KEY": "sk-one"}):
            got = neuralwatt.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["sk-one", "sk-two"])
        self.assertEqual(neuralwatt.names()[account_of("sk-two")], ["neuralwatt-2"])

    def test_an_annual_plans_allowance_has_no_reset_at_the_years_end(self):
        body = dict(self.SUB, subscription=dict(self.SUB["subscription"], billing_interval="year"))
        (month, _) = neuralwatt.limits(body)
        self.assertEqual((month["resets_at"], month["used_at_least"]), (None, 0.25))

    def test_an_answer_with_nothing_recognised_is_unread(self):
        got = neuralwatt.read(Credential("a", {"key": "k"}), NOW, self.up(Answer({"snapshot_at": "x"}, 200, None)))
        self.assertEqual((got["status"], got["why"]), ("unread", "no-limits"))


class DeepSeek(Base):
    BODY = {"is_available": True, "balance_infos": [
        {"currency": "USD", "total_balance": "12.50", "granted_balance": "2.50", "topped_up_balance": "10.00"}]}

    def test_the_prepaid_balance_is_the_whole_reading(self):
        got = deepseek.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(self.BODY, 200, None)))
        self.assertEqual((got["status"], got["limits"], got["plan"]), ("ok", [], None))
        c = got["credits"]
        self.assertEqual((c["balance"], c["currency"], c["enabled"], c["used"], c["limit"]),
                         (12.5, "USD", True, None, None))
        self.assertEqual(self.calls, ["https://api.deepseek.com/user/balance"])

    def test_an_account_the_vendor_calls_unavailable_is_not_enabled(self):
        body = dict(self.BODY, is_available=False, balance_infos=[dict(self.BODY["balance_infos"][0], total_balance="0.00")])
        c = deepseek.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(body, 200, None)))["credits"]
        self.assertEqual((c["balance"], c["enabled"]), (0.0, False))

    def test_the_wrapper_env_file_and_the_environment_are_an_account_once(self):
        (self.home / ".config").mkdir()
        (self.home / ".config" / "claude-ds.env").write_text("DEEPSEEK_API_KEY='sk-one'\n")
        (self.home / ".config" / "claude-ds-2.env").write_text("DEEPSEEK_API_KEY=sk-two\n")
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-one"}):
            got = deepseek.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["sk-one", "sk-two"])
        self.assertEqual(deepseek.names()[account_of("sk-two")], ["claude-ds-2"])

    def test_an_answer_with_no_balance_is_unread(self):
        for body in ({"is_available": True, "balance_infos": []}, {"balance_infos": [{"total_balance": "n/a"}]}):
            got = deepseek.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(body, 200, None)))
            self.assertEqual((got["status"], got["why"]), ("unread", "no-limits"))

    def test_a_refused_key_is_refused(self):
        got = deepseek.read(Credential("a", {"key": "k"}), NOW, self.up(Answer(None, 401, "http-401")))
        self.assertEqual(got["status"], "refused")


class CommandCode(Base):
    RESET_5H = int((NOW + timedelta(hours=4)).timestamp() * 1000)
    CREDITS = {"credits": {"belowThreshold": False, "creditThreshold": 0, "monthlyCredits": 52.5,
                           "purchasedCredits": 5, "freeCredits": 0},
               "windowLimits": {"limited": True, "exceeded": None,
                                "fiveHour": {"used": 3.5, "cap": 14, "exceeded": False, "resetAt": RESET_5H},
                                "weekly": {"used": 35, "cap": 35, "exceeded": True,
                                           "resetAt": int((NOW + timedelta(days=3)).timestamp() * 1000)}}}
    SUB = {"success": True, "data": {"status": "active", "planId": "individual-goat",
                                     "currentPeriodStart": "2026-09-01T05:55:22.000Z",
                                     "currentPeriodEnd": "2026-10-01T05:55:22.000Z"}}

    def api(self, credits, sub):
        def get(url, headers, now):
            self.calls.append(url)
            return credits if url == commandcode.CREDITS_URL else sub
        return get

    def ok(self, body):
        return Answer(body, 200, None)

    CATALOG = {"data": [{"id": "zai-org/GLM-5.3"}, {"id": "stealth/glyph-cluster:free"},
                        {"id": "tencent/hy3-paid"}]}

    def test_models_read_lists_the_full_catalog_none_dispatchable(self):
        got = commandcode.models(Credential("a", {"key": "k"}), NOW,
                                 self.up(Answer(self.CATALOG, 200, None)))
        self.assertEqual(got["status"], "ok")
        self.assertEqual([r["id"] for r in got["routes"]],
                         ["stealth/glyph-cluster:free", "tencent/hy3-paid", "zai-org/GLM-5.3"])
        self.assertTrue(all(not r["dispatchable"] for r in got["routes"]))

    def test_models_read_refused_keeps_the_refusal_vocabulary(self):
        got = commandcode.models(Credential("a", {"key": "k"}), NOW,
                                 self.up(Answer(None, 403, "http-403")))
        self.assertEqual((got["status"], got["why"], got["routes"]), ("refused", "http-403", []))


    def test_both_windows_and_the_month_are_read_with_their_resets(self):
        got = commandcode.read(Credential("a", {"key": "k"}), NOW, self.api(self.ok(self.CREDITS), self.ok(self.SUB)))
        five, week, month = got["limits"]
        self.assertEqual((five["role"], five["used_at_least"], five["held"]), ("session", 0.25, False))
        self.assertEqual(five["resets_at"], (NOW + timedelta(hours=4)).isoformat())
        self.assertEqual((week["role"], week["used_at_least"], week["held"], week["held_why"]),
                         ("weekly", 1.0, True, "exceeded"))
        # 52.50 of GOAT's 70 left is a quarter spent; the month ends with the subscription period.
        self.assertEqual((month["role"], month["used_at_least"], month["resets_at"]),
                         ("month", 0.25, "2026-10-01T05:55:22+00:00"))
        self.assertEqual((got["status"], got["plan"]), ("ok", "individual-goat"))
        self.assertEqual((got["credits"]["balance"], got["credits"]["enabled"]), (5.0, True))

    def test_a_window_not_yet_opened_has_no_reset_and_is_not_forgotten(self):
        body = json.loads(json.dumps(self.CREDITS))
        body["windowLimits"]["fiveHour"] = {"used": 0, "cap": 14, "exceeded": False, "resetAt": 0}
        (five, *_) = commandcode.windows(body, NOW)
        self.assertEqual((five["resets_at"], five["used_at_least"]), (None, 0.0))

    def test_windows_the_vendor_says_it_does_not_enforce_are_not_reported(self):
        body = dict(self.CREDITS, windowLimits=dict(self.CREDITS["windowLimits"], limited=False))
        self.assertEqual(commandcode.windows(body, NOW), [])

    def test_a_grant_above_the_plan_counts_as_the_allowance_not_negative_use(self):
        credit = dict(self.CREDITS["credits"], monthlyCredits=90)
        self.assertEqual(commandcode.month(credit, self.SUB["data"])["used_at_least"], 0.0)

    def test_an_unknown_plan_or_lapsed_subscription_has_no_month(self):
        credit = self.CREDITS["credits"]
        self.assertIsNone(commandcode.month(credit, dict(self.SUB["data"], planId="individual-new")))
        self.assertIsNone(commandcode.month(credit, dict(self.SUB["data"], status="canceled")))

    def test_the_windows_stand_when_the_subscription_cannot_be_read(self):
        got = commandcode.read(Credential("a", {"key": "k"}), NOW,
                               self.api(self.ok(self.CREDITS), Answer(None, 500, "http-500")))
        self.assertEqual([l["name"] for l in got["limits"]], ["five_hour", "seven_day"])
        self.assertIsNone(got["plan"])

    def test_a_refused_key_is_refused_without_asking_for_the_subscription(self):
        got = commandcode.read(Credential("a", {"key": "k"}), NOW,
                               self.api(Answer(None, 401, "http-401"), self.ok(self.SUB)))
        self.assertEqual((got["status"], got["why"]), ("refused", "http-401"))
        self.assertEqual(self.calls, [commandcode.CREDITS_URL])

    def test_every_env_file_and_the_environment_is_an_account_once(self):
        (self.home / ".config").mkdir()
        (self.home / ".config" / "commandcode.env").write_text('export COMMAND_CODE_API_KEY="user_one"\n')
        (self.home / ".config" / "commandcode-2.env").write_text("COMMAND_CODE_API_KEY=user_two\n")
        with mock.patch.dict(os.environ, {"COMMAND_CODE_API_KEY": "user_one"}):
            got = commandcode.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["user_one", "user_two"])
        self.assertEqual(commandcode.names()[account_of("user_two")], ["commandcode-2"])


class EnvFiles(Base):
    def env(self, text: str | bytes, name: str = "x.env") -> Path:
        f = self.tmp / name
        f.write_bytes(text) if isinstance(text, bytes) else f.write_text(text)
        return f

    def test_a_value_reads_as_a_shell_sourcing_the_file_would_leave_it(self):
        cases = {'K=plain\n': "plain", 'export K="quoted # kept"\n': "quoted # kept",
                 "K='single'  # note\n": "single", "K=bare # note\n": "bare", "K=tab\t# note\n": "tab",
                 "K=first\nK=second\n": "second", "K=\n": None, "OTHER=x\n": None}
        for text, want in cases.items():
            self.assertEqual(env_value(self.env(text), "K"), want, text)

    def test_an_unreadable_or_missing_file_has_no_key(self):
        self.assertIsNone(env_value(self.env(b"K=\xff\xfe\n"), "K"))
        self.assertIsNone(env_value(self.tmp / "absent.env", "K"))

    def test_a_named_file_matching_the_glob_is_listed_once_by_identity(self):
        config = self.home / ".config"
        config.mkdir()
        second = config / "b.env"
        second.write_text("K=second\n")
        first = config / "a.env"
        first.write_text("K=first\n")
        symlink = self.tmp / "symlink.env"
        symlink.symlink_to(second)
        hardlink = self.tmp / "hardlink.env"
        hardlink.hardlink_to(second)
        for named in (second, config / ".." / ".config" / "b.env",
                      Path(os.path.relpath(second)), symlink, hardlink):
            with self.subTest(named=named), mock.patch.dict(os.environ, {"NAMED": str(named)}):
                self.assertEqual(EnvKeys("K", "*.env", named="NAMED").files(), [first, second])

    def test_a_named_only_file_is_appended_after_the_sorted_glob(self):
        config = self.home / ".config"
        config.mkdir()
        second = config / "b.env"
        second.write_text("K=second\n")
        first = config / "a.env"
        first.write_text("K=first\n")
        for named in (self.env("K=session\n", "a-session.env"), self.tmp / "absent.env"):
            with self.subTest(named=named), mock.patch.dict(os.environ, {"NAMED": str(named)}):
                self.assertEqual(EnvKeys("K", "*.env", named="NAMED").files(), [first, second, named])

    def test_an_unset_or_empty_named_variable_keeps_the_sorted_glob(self):
        config = self.home / ".config"
        config.mkdir()
        second = config / "b.env"
        second.touch()
        first = config / "a.env"
        first.touch()
        for value in (None, ""):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"NAMED": ""}):
                if value is None:
                    del os.environ["NAMED"]
                self.assertEqual(EnvKeys("K", "*.env", named="NAMED").files(), [first, second])
                self.assertEqual(EnvKeys("K", "*.env").files(), [first, second])

    def test_a_dangling_glob_symlink_does_not_prevent_named_file_deduplication(self):
        config = self.home / ".config"
        config.mkdir()
        dangling = config / "a.env"
        dangling.symlink_to(self.tmp / "absent.env")
        matched = config / "b.env"
        matched.write_text("K=matched\n")
        with mock.patch.dict(os.environ, {"NAMED": str(matched)}):
            self.assertEqual(EnvKeys("K", "*.env", named="NAMED").files(), [dangling, matched])

    def test_a_named_dangling_glob_path_is_listed_once(self):
        config = self.home / ".config"
        config.mkdir()
        dangling = config / "a.env"
        dangling.symlink_to(self.tmp / "absent.env")
        with mock.patch.dict(os.environ, {"NAMED": str(dangling)}):
            self.assertEqual(EnvKeys("K", "*.env", named="NAMED").files(), [dangling])

    def test_a_named_session_file_outside_config_is_found(self):
        f = self.env("K=inside\n", "session.env")
        with mock.patch.dict(os.environ, {"NAMED": str(f)}):
            got = EnvKeys("K", "none*.env", named="NAMED").discover()
        self.assertEqual([c.secret["key"] for c in got], ["inside"])


class Zai(Base):
    def env(self, name: str, key: str) -> Path:
        (self.home / ".config").mkdir(exist_ok=True)
        f = self.home / ".config" / name
        f.write_text(f'GLM_API_KEY="{key}"\nCLAUDE_CONFIG_DIR="$HOME/.claude-glm"\n')
        return f

    def test_every_wrappers_key_is_an_account_even_inside_one_glm_session(self):
        self.env("claude-glm.env", "key-one")
        second = self.env("claude-glm-2.env", "key-two")
        # A claude-glm-2 session exports its own file and key; the first account stays in view.
        with mock.patch.dict(os.environ, {"CLAUDE_GLM_ENV": str(second), "GLM_API_KEY": "key-two"}):
            got = zai.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["key-one", "key-two"])
        self.assertEqual({c.account for c in got}, {account_of("key-one"), account_of("key-two")})

    def test_a_team_key_reads_its_usage_as_the_team_it_names(self):
        f = self.env("claude-glm-ark.env", "team-key")
        f.write_text(f.read_text() + "GLM_ORGANIZATION_ID=org-1\nGLM_PROJECT_ID=proj_2\n")
        self.env("claude-glm.env", "own-key")
        seen = {}

        def get(url, headers, now):
            seen[headers["Authorization"]] = (url, headers.get("Bigmodel-Organization"),
                                              headers.get("Bigmodel-Project"))
            return Answer({"data": {"limits": []}}, 200, None)
        with mock.patch.dict(os.environ):
            os.environ.pop("GLM_API_KEY", None)
            for c in zai.discover():
                zai.read(c, NOW, get)
        self.assertEqual(seen["Bearer team-key"], (zai.URL + "?type=2", "org-1", "proj_2"))
        self.assertEqual(seen["Bearer own-key"], (zai.URL, None, None))

    def test_a_key_on_another_host_is_read_and_named_there(self):
        f = self.env("claude-glm-cn.env", "cn-key")
        f.write_text(f.read_text() + "GLM_HOST=open.bigmodel.cn\nGLM_ORGANIZATION_ID=org-1\nGLM_PROJECT_ID=proj_2\n")
        seen = []

        def get(url, headers, now):
            seen.append(url)
            return Answer({"data": {"limits": [], "userCode": "Ey8=", "customerNumber": "86"}}, 200, None)
        with mock.patch.dict(os.environ):
            os.environ.pop("GLM_API_KEY", None)
            [c] = zai.discover()
            zai.read(c, NOW, get)
            self.assertEqual(zai.whoami(c, NOW, get)[0], "Ey8=")
        # bigmodel.cn has no zaiUserInfo; asking api.z.ai would name a different site's customer.
        self.assertEqual(seen, ["https://open.bigmodel.cn/api/monitor/usage/quota/limit?type=2",
                                "https://open.bigmodel.cn/api/biz/invitation/info"])

    def test_a_token_limit_answered_as_a_percentage_is_a_usage_window(self):
        at = int((NOW + timedelta(days=3)).timestamp() * 1000)
        got = {l["window_minutes"]: l for l in zai.limits({"data": {"limits": [
            {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 0},
            {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 9, "nextResetTime": at},
            {"type": "TIME_LIMIT", "unit": 5, "number": 1, "usage": 4000, "currentValue": 0,
             "percentage": 0, "nextResetTime": at}]}}, NOW)}
        self.assertEqual((got[10080]["name"], got[10080]["used_at_least"]), ("seven_day", 0.09))
        # Unopened: no reset time, but zero is what the account says, not unknown.
        self.assertEqual((got[300]["name"], got[300]["used_at_least"]), ("five_hour", 0.0))
        self.assertNotIn("seven_day", [l["name"] for l in got.values() if l["kind"] == "TIME_LIMIT"])

    def test_model_route_failures_keep_the_quota_refusal_and_claim_no_models(self):
        cred = Credential("a", {"key": "fixture-key"})
        cases = [(Answer(None, 401, "http-401"), "refused", "http-401"),
                 (Answer(None, 429, "http-429", NOW + timedelta(minutes=5)), "refused", "http-429"),
                 (Answer(None, None, "unreachable"), "unread", "unreachable"),
                 (Answer({"success": False, "code": 1001}, 200, None), "refused", "vendor-1001"),
                 (Answer({"success": True, "data": {}}, 200, None), "unread", "no-limits")]
        for answer, status, why in cases:
            with self.subTest(why=why):
                with mock.patch.object(zai, "discover", return_value=[cred]), \
                        mock.patch.object(zai, "whoami", return_value=(None, None)):
                    [got] = cache.routes_through(zai, max_age=0, clock=lambda: NOW,
                                                 get=self.up(answer), directory=self.tmp / why)
                self.assertEqual((got["status"], got["why"], got["routes"], got["limits"]),
                                 (status, why, [], []))
                self.assertEqual(got["retry_until"], answer.retry_until.isoformat() if answer.retry_until else None)

    def test_an_idle_credit_limit_window_is_unopened_not_unknown(self):
        # A credit plan's idle five-hour window answers no reset time with zero use (#214); either
        # zero — the percentage or the value — is the account saying nothing is used.
        got = zai.limits({"data": {"limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 0,
             "nextResetTime": None, "usage": 28000, "currentValue": 0},
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "nextResetTime": None,
             "usage": 28000, "currentValue": 0}]}}, NOW)
        self.assertEqual([(l["name"], l["kind"], l["used_at_least"]) for l in got],
                         [("five_hour", "CREDIT_LIMIT", 0.0)] * 2)


class Kimi(Base):
    def env(self, name: str, key: str) -> Path:
        (self.home / ".config").mkdir(exist_ok=True)
        f = self.home / ".config" / name
        f.write_text(f'KIMI_API_KEY="{key}"\nCLAUDE_CONFIG_DIR="$HOME/.claude-kimi"\n')
        return f

    def test_every_wrappers_key_is_an_account_even_inside_one_kimi_session(self):
        self.env("claude-kimi.env", "key-one")
        second = self.env("claude-kimi-2.env", "key-two")
        with mock.patch.dict(os.environ, {"CLAUDE_KIMI_ENV": str(second), "KIMI_API_KEY": "key-two"}):
            got = kimi.discover()
        self.assertEqual(sorted(c.secret["key"] for c in got), ["key-one", "key-two"])
        self.assertEqual({c.account for c in got}, {account_of("key-one"), account_of("key-two")})

    def test_the_real_counts_are_read_ahead_of_the_vendors_broken_ratio(self):
        # The real /usages shape: `usage`/`limits` give real, non-zero counts (as strings) for the
        # same two windows `usages.limit_5h/7d.used_ratio` also names — but confirmed live against
        # the account (and MoonshotAI/kimi-code#3951) to sit stuck at 0 regardless of real usage.
        # The counts must win.
        body = {"usages": {"limit_5h": {"used_ratio": 0, "reset_time": "2026-09-23T14:28:58Z"},
                           "limit_7d": {"used_ratio": 0, "reset_time": "2026-09-28T09:28:58Z"}},
                "usage": {"limit": "100", "used": "61", "resetTime": "2026-09-28T09:28:59.213744Z"},
                "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                           "detail": {"limit": "100", "used": "38", "resetTime": "2026-09-23T14:28:59.213744Z"}}]}
        got = {l["name"]: l for l in kimi.limits(body, NOW)}
        self.assertEqual(set(got), {"five_hour", "seven_day"})
        self.assertEqual((got["five_hour"]["used_at_least"], got["seven_day"]["used_at_least"]), (0.38, 0.61))

    def test_the_ratio_is_read_only_when_the_counts_are_entirely_absent(self):
        got = kimi.limits({"usages": {"limit_5h": {"used_ratio": 0.5, "reset_time": "2026-09-23T14:28:58Z"}}}, NOW)
        self.assertEqual([(l["name"], l["used_at_least"]) for l in got], [("five_hour", 0.5)])

    def test_the_string_typed_limit_and_used_fields_are_parsed_as_numbers(self):
        got = kimi.limits({"usage": {"limit": "100", "used": "61"}}, NOW)
        self.assertAlmostEqual(got[0]["used_at_least"], 0.61)

    def test_windowed_limits_are_named_from_their_duration_and_unit(self):
        at = (NOW + timedelta(days=3)).isoformat().replace("+00:00", "Z")
        body = {"limits": [
            {"window": {"duration": 5, "timeUnit": "HOUR"}, "detail": {"limit": 100, "used": 30}},
            {"window": {"duration": 7, "timeUnit": "DAY"}, "detail": {"limit": 1000, "used": 90, "resetTime": at}}]}
        got = {l["name"]: l for l in kimi.limits(body, NOW)}
        self.assertEqual((got["five_hour"]["window_minutes"], got["five_hour"]["used_at_least"]), (300, 0.3))
        self.assertEqual((got["seven_day"]["window_minutes"], got["seven_day"]["used_at_least"],
                          got["seven_day"]["resets_at"]), (10080, 0.09, at.replace("Z", "+00:00")))

    def test_the_top_level_usage_total_is_the_weekly_window(self):
        got = kimi.limits({"usage": {"limit": 1000, "used": 400}}, NOW)
        self.assertEqual([(l["name"], l["window_minutes"], l["used_at_least"]) for l in got],
                         [("seven_day", 10080, 0.4)])

    def test_a_seven_day_entry_in_limits_is_not_duplicated_by_the_usage_aggregate(self):
        # Both name the same window: `limits[]`'s own entry must win, and `usage` must not also
        # append a second "seven_day" row.
        body = {"limits": [{"window": {"duration": 7, "timeUnit": "DAY"}, "detail": {"limit": 1000, "used": 90}}],
                "usage": {"limit": 1000, "used": 400}}
        got = [l for l in kimi.limits(body, NOW) if l["name"] == "seven_day"]
        self.assertEqual([l["used_at_least"] for l in got], [0.09])

    def test_an_unrecognised_unit_string_does_not_substring_match_a_known_one(self):
        # "HOUR" must not match inside an unrelated word that happens to contain it.
        minutes = kimi._window_minutes({"duration": 5, "timeUnit": "SOMEHOURISH"})
        self.assertIsNone(minutes)

    def test_a_non_finite_value_is_read_as_unknown_not_a_crash(self):
        for bad in ("Infinity", "-Infinity", "NaN"):
            self.assertIsNone(kimi._float(bad), bad)
        got = kimi.limits({"limits": [{"window": {"duration": "Infinity", "timeUnit": "HOUR"},
                                       "detail": {"limit": 100, "used": 10}}]}, NOW)
        self.assertEqual([l["window_minutes"] for l in got], [None])

    def test_a_duration_whose_product_overflows_is_read_as_unknown_not_a_crash(self):
        # "1e308" is itself finite; only `duration * per_minute` (1440 for DAY) overflows.
        self.assertIsNone(kimi._window_minutes({"duration": "1e308", "timeUnit": "DAY"}))

    def test_a_remaining_figure_without_used_is_read_as_used(self):
        got = kimi.limits({"usage": {"limit": 100, "remaining": 70}}, NOW)
        self.assertEqual(got[0]["used_at_least"], 0.3)

    def test_a_relative_reset_in_seconds_is_read_against_now(self):
        got = kimi.limits({"usage": {"limit": 100, "used": 1, "reset_in": 3600}}, NOW)
        self.assertEqual(got[0]["resets_at"], (NOW + timedelta(hours=1)).isoformat())

    def test_a_404_falls_back_to_the_singular_usage_endpoint(self):
        def get(url, headers, now):
            self.calls.append(url)
            return Answer(None, 404, "http-404") if url == kimi.URL else Answer({"usage": {"limit": 10, "used": 1}}, 200, None)
        got = kimi.read(Credential("a", {"key": "k"}), NOW, get)
        self.assertEqual((self.calls, got["status"], got["limits"][0]["used_at_least"]),
                         ([kimi.URL, kimi.FALLBACK_URL], "ok", 0.1))

    def test_a_reply_with_no_readable_limits_is_unread_not_a_guess(self):
        got = kimi.read(Credential("a", {"key": "k"}), NOW, self.up(Answer({}, 200, None)))
        self.assertEqual((got["status"], got["why"]), ("unread", "no-limits"))


class Whoami(unittest.TestCase):
    """Each identity source answers only the id: nothing else it says leaves `whoami`."""

    CRED = Credential("kid", {"key": "fixture-key"})

    def ask(self, adapter, body, status=200):
        seen = []

        def get(url, headers, now):
            seen.append((url, headers["Authorization"]))
            return Answer(body, status, None if body is not None else f"http-{status}")
        got, _ = adapter.whoami(self.CRED, NOW, get)
        self.assertEqual(seen, [(adapter.WHOAMI_URL, "Bearer fixture-key")])
        return got

    def test_zai_names_the_customer_and_nothing_personal(self):
        body = {"data": {"customerNumber": "86751791792805001", "email": "someone@example.com",
                         "zuserId": "8be460d4"}}
        self.assertEqual(self.ask(zai, body), "86751791792805001")

    def test_zai_names_no_one_without_a_customer_number(self):
        self.assertIsNone(self.ask(zai, {"data": {}}))
        self.assertIsNone(self.ask(zai, {"data": {"customerNumber": ""}}))

    def test_kimi_names_the_user_and_nothing_personal(self):
        body = {"user_id": "d4mkekqn754e7ngc48v0", "email": "someone@example.com", "nickname": "Someone"}
        self.assertEqual(self.ask(kimi, body), "d4mkekqn754e7ngc48v0")

    def test_commandcode_names_the_user_and_nothing_personal(self):
        body = {"success": True, "user": {"id": "c280f8f7", "email": "someone@example.com"}, "org": None}
        self.assertEqual(self.ask(commandcode, body), "c280f8f7")

    def test_a_refusal_or_a_malformed_answer_names_no_one(self):
        for adapter in (zai, kimi, commandcode):
            with self.subTest(vendor=adapter.VENDOR):
                self.assertIsNone(self.ask(adapter, None, 503))
                self.assertIsNone(self.ask(adapter, {"user_id": 7, "user": "x", "data": "x"}))


class LastGood(Base):
    def adapter(self, answer):
        return SimpleNamespace(VENDOR="x", discover=lambda: [Credential("a", {})],
                               read=lambda c, now, get: (
                                   {"schema": 1, "vendor": "x", "account": "a", "taken_at": now.isoformat(),
                                    "source": "api", "status": "ok", "why": None, "retry_until": None, "limits": []}
                                   if answer is None else
                                   {"schema": 1, "vendor": "x", "account": "a", "taken_at": now.isoformat(),
                                    "source": "api", "status": answer[0], "why": answer[1],
                                    "retry_until": None, "limits": []}))

    def test_a_cache_write_reusing_a_readable_tmp_is_private(self):
        path = cache.default_dir() / "x.json"
        path.parent.mkdir(parents=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("stale reading")
        tmp.chmod(0o644)
        self.assertEqual(tmp.stat().st_mode & 0o777, 0o644)
        cache.through(self.adapter(None), max_age=300, clock=lambda: NOW, get=None)
        self.assertEqual(json.loads(path.read_text()), {"readings": [
            {"schema": 1, "vendor": "x", "account": "a", "taken_at": NOW.isoformat(),
             "source": "api", "status": "ok", "why": None, "retry_until": None, "limits": []}],
            "history": {}})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_network_failure_keeps_the_last_good_reading_with_its_age(self):
        cache.through(self.adapter(None), max_age=300, clock=lambda: NOW, get=None)
        got = cache.through(self.adapter(("unread", "unreachable")), max_age=300,
                            clock=lambda: NOW + timedelta(minutes=10), get=None)[0]
        self.assertEqual((got["status"], got["taken_at"]), ("ok", NOW.isoformat()))

    def test_an_auth_refusal_replaces_it(self):
        cache.through(self.adapter(None), max_age=300, clock=lambda: NOW, get=None)
        got = cache.through(self.adapter(("refused", "http-401")), max_age=300,
                            clock=lambda: NOW + timedelta(minutes=10), get=None)[0]
        self.assertEqual((got["status"], got["why"]), ("refused", "http-401"))


class OpenAIRequestBinding(Base):
    AUTH_CLAIM = "https://api.openai.com/auth"
    TOKEN = "fixture-openai-access-secret"
    BODY = {"account_id": "workspace-a", "plan_type": "fixture-a",
            "rate_limit": {"allowed": True, "limit_reached": False,
                           "primary_window": {"used_percent": 17, "limit_window_seconds": 18000,
                                              "reset_at": int((NOW + timedelta(hours=2)).timestamp())},
                           "secondary_window": None}}

    def setUp(self):
        super().setUp()
        self.codex = self.tmp / "codex"
        self.codex.mkdir()
        p = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex)})
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def jwt(payload):
        part = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"header.{part}.signature"

    def auth(self, tokens):
        (self.codex / "auth.json").write_text(json.dumps(
            {"tokens": {"access_token": self.TOKEN, **tokens}}))

    def cred(self, account="workspace-a", **secret):
        return Credential(account, {"access_token": self.TOKEN, "account_id": "workspace-a", **secret})

    def assert_neutral(self, got, why):
        self.assertEqual((got["status"], got["why"], got["limits"], got["plan"], got["credits"]),
                         ("unread", why, [], None, None))
        self.assertIsNone(got["retry_until"])

    def test_missing_null_or_empty_selection_uses_stored_id_token_account(self):
        id_token = self.jwt({self.AUTH_CLAIM: {"chatgpt_account_id": "workspace-a"}})
        for selected in ({}, {"account_id": None}, {"account_id": ""}):
            with self.subTest(selected=selected):
                self.auth(dict(selected, id_token=id_token))
                [cred] = openai.discover()
                self.assertEqual((cred.account, cred.secret["account_id"]), ("workspace-a", "workspace-a"))
                self.assertEqual(cred.secret["access_token"], self.TOKEN)
                self.assertNotIn("id_token", cred.secret)

    def test_explicit_workspace_wins_over_creation_time_id_token_metadata(self):
        for id_token in (None, "invalid", self.jwt({self.AUTH_CLAIM: {"chatgpt_account_id": "workspace-b"}})):
            with self.subTest(id_token=id_token):
                self.auth({"account_id": "workspace-a", "id_token": id_token})
                [cred] = openai.discover()
                self.assertEqual((cred.account, cred.secret["account_id"]), ("workspace-a", "workspace-a"))

    def test_invalid_nonempty_selection_is_not_repaired_from_id_token(self):
        for selected in (False, 7, [], {}, " workspace-a", "workspace-a ", "workspace\ta",
                         "workspace\na", "workspace\ra", "workspace\x00a", "workspace\x7fa", "工作区"):
            with self.subTest(selected=selected):
                self.auth({"account_id": selected, "id_token": self.jwt(
                    {self.AUTH_CLAIM: {"chatgpt_account_id": "workspace-a"}})})
                self.assertEqual(openai.discover(), [])

    def test_missing_or_malformed_id_metadata_does_not_infer_an_account(self):
        malformed = (None, "", 12, {}, "not-jwt", "header.!.signature", "header._w.signature",
                     "header.é.signature", "header.ey.signature", self.jwt([]), self.jwt(None),
                     self.jwt({"sub": "workspace-a", "email": "workspace-a", "chatgpt_account_id": "workspace-a"}),
                     self.jwt({self.AUTH_CLAIM: []}), self.jwt({self.AUTH_CLAIM: None}))
        malformed += tuple(self.jwt({self.AUTH_CLAIM: {"chatgpt_account_id": bad}})
                           for bad in (None, "", False, 1, [], {}, " a", "a ", "a\n", "é"))
        for id_token in malformed:
            with self.subTest(id_token=id_token):
                self.auth({"id_token": id_token})
                self.assertEqual(openai.discover(), [])
        self.auth({"access_token": self.jwt({self.AUTH_CLAIM: {"chatgpt_account_id": "workspace-a"}})})
        self.assertEqual(openai.discover(), [], "only the stored ID token supplies account fallback")

    def test_default_home_discovery_is_unchanged(self):
        default = self.home / ".codex"
        default.mkdir()
        (default / "auth.json").write_text(json.dumps({"tokens": {
            "account_id": "workspace-a", "access_token": self.TOKEN}}))
        with mock.patch.dict(os.environ):
            os.environ.pop("CODEX_HOME", None)
            [cred] = openai.discover()
        self.assertEqual(cred.account, "workspace-a")

    def test_invalid_direct_account_header_pair_makes_no_request(self):
        bad = (None, "", False, 1, [], {}, " a", "a ", "a\t", "a\n", "a\r", "a\x00", "a\x7f", "é")
        for value in bad:
            for cred in (self.cred(value), self.cred(account_id=value)):
                with self.subTest(account=cred.account, header=value):
                    got = openai.read(cred, NOW, self.up(Answer(self.BODY, 200, None)))
                    self.assert_neutral(got, "invalid-account")
                    self.assertEqual(self.calls, [])
        got = openai.read(Credential("workspace-a", {"access_token": self.TOKEN}), NOW,
                          self.up(Answer(self.BODY, 200, None)))
        self.assert_neutral(got, "invalid-account")
        self.assertEqual(self.calls, [])

    def test_direct_workspace_label_must_equal_requested_header(self):
        got = openai.read(self.cred("workspace-b"), NOW, self.up(Answer(self.BODY, 200, None)))
        self.assert_neutral(got, "credential-account-mismatch")
        self.assertEqual(self.calls, [])

    def test_unusable_direct_tokens_make_no_request(self):
        for secret in ({}, {"access_token": None}, {"access_token": ""}, {"access_token": 7},
                       {"access_token": []}, {"access_token": {}}, {"access_token": " "},
                       {"access_token": " token"}, {"access_token": "token "}, {"access_token": "to ken"},
                       {"access_token": "to\nken"}, {"access_token": "to\x7fken"}, {"access_token": "令牌"}):
            with self.subTest(secret=secret):
                got = openai.read(Credential("workspace-a", {"account_id": "workspace-a", **secret}), NOW,
                                  self.up(Answer(self.BODY, 200, None)))
                self.assert_neutral(got, "no-credential")
                self.assertEqual(self.calls, [])

    def test_expired_access_token_is_not_sent_or_refreshed(self):
        for expires in (NOW - timedelta(seconds=1), NOW):
            with self.subTest(expires=expires):
                token = self.jwt({"exp": expires.timestamp()})
                got = openai.read(self.cred(access_token=token), NOW, self.up(Answer(self.BODY, 200, None)))
                self.assert_neutral(got, "credential-expired")
                self.assertEqual(self.calls, [])

    def test_expiry_keeps_the_existing_permissive_payload_decode(self):
        token = self.jwt({"exp": (NOW - timedelta(seconds=1)).timestamp()})
        token = token.replace(".signature", "!!!!.signature")
        got = openai.read(self.cred(access_token=token), NOW, self.up(Answer(self.BODY, 200, None)))
        self.assert_neutral(got, "credential-expired")
        self.assertEqual(self.calls, [])

    def test_unknown_expiry_and_future_token_keep_existing_request_behavior(self):
        for payload in (None, [], {"exp": "soon"}, {"exp": 10**100}, {"exp": (NOW + timedelta(hours=1)).timestamp()}):
            with self.subTest(payload=payload):
                got = openai.read(self.cred(access_token=self.jwt(payload)), NOW,
                                  self.up(Answer(self.BODY, 200, None)))
                self.assertEqual((got["status"], got["account"]), ("ok", "workspace-a"))
        for token in (self.TOKEN, "header.!.signature", "header._w.signature", "header.ey.signature"):
            with self.subTest(token=token):
                got = openai.read(self.cred(access_token=token), NOW, self.up(Answer(self.BODY, 200, None)))
                self.assertEqual(got["status"], "ok")

    def test_matching_absent_or_null_echo_keeps_explicit_header_compatibility(self):
        for echo in ({}, {"account_id": None}, {"account_id": "workspace-a"}):
            with self.subTest(echo=echo):
                body = {k: v for k, v in self.BODY.items() if k != "account_id"}
                def get(url, headers, now):
                    self.assertEqual((url, headers, now), (openai.URL, {
                        "Authorization": f"Bearer {self.TOKEN}", "ChatGPT-Account-Id": "workspace-a"}, NOW))
                    return Answer(dict(body, **echo), 200, None)
                got = openai.read(self.cred(), NOW, get)
                self.assertEqual((got["status"], got["account"], got["plan"], got["limits"][0]["used_at_least"]),
                                 ("ok", "workspace-a", "fixture-a", .17))

    def test_echo_mismatch_is_rejected_before_limits_or_plan_translation(self):
        class Body(dict):
            def get(self, key, default=None):
                if key != "account_id":
                    raise AssertionError("translated rejected response")
                return super().get(key, default)
        body = Body(self.BODY, account_id="workspace-b", rate_limit=[], plan_type="wrong-plan")
        got = openai.read(self.cred(), NOW, self.up(Answer(body, 200, None)))
        self.assert_neutral(got, "response-account-mismatch")
        self.assertEqual(got["account"], "workspace-a")

    def test_malformed_nonnull_echo_is_rejected_before_translation(self):
        for echo in ("", False, 1, [], {}, " workspace-a", "workspace-a ", "a\n", "a\x7f", "é"):
            with self.subTest(echo=echo), \
                 mock.patch.object(openai, "limits", side_effect=AssertionError("translated rejected response")):
                got = openai.read(self.cred(), NOW,
                                  self.up(Answer(dict(self.BODY, account_id=echo), 200, None)))
                self.assert_neutral(got, "response-account-invalid")

    def test_request_uses_a_detached_secret_snapshot(self):
        cred = self.cred()
        def get(url, headers, now):
            cred.secret.update(access_token="changed-token-secret", account_id="workspace-b")
            self.assertEqual(headers, {"Authorization": f"Bearer {self.TOKEN}",
                                       "ChatGPT-Account-Id": "workspace-a"})
            return Answer(self.BODY, 200, None)
        got = openai.read(cred, NOW, get)
        self.assertEqual((got["status"], got["account"], got["limits"][0]["used_at_least"]),
                         ("ok", "workspace-a", .17))

    def test_transport_failures_keep_the_existing_bounded_diagnostic(self):
        until = NOW + timedelta(minutes=5)
        got = openai.read(self.cred(), NOW, self.up(Answer(None, 429, "http-429", until)))
        self.assertEqual((got["account"], got["status"], got["why"], got["retry_until"], got["limits"]),
                         ("workspace-a", "refused", "http-429", until.isoformat(), []))

    def test_diagnostics_and_cache_do_not_serialize_secrets_or_rejected_response_material(self):
        id_token = self.jwt({self.AUTH_CLAIM: {"chatgpt_account_id": "workspace-a"},
                             "email": "private-email-marker", "sub": "private-sub-marker"})
        self.auth({"id_token": id_token})
        [cred] = openai.discover()
        directory = self.tmp / "binding-cache"
        response = dict(self.BODY, account_id=f"{self.tmp}\nprivate-echo-marker", plan_type="private-plan-marker")
        adapter = SimpleNamespace(VENDOR="openai", discover=lambda: [cred], read=openai.read)
        got = cache.through(adapter, max_age=0, clock=lambda: NOW,
                            get=self.up(Answer(response, 200, None)), directory=directory)
        invalid = openai.read(self.cred(f"{self.tmp}\ninvalid-account-marker"), NOW,
                              self.up(Answer(self.BODY, 200, None)))
        dumped = json.dumps([got, invalid]) + repr(cred) + (directory / "openai.json").read_text()
        for secret in (self.TOKEN, id_token, str(self.tmp), "private-email-marker", "private-sub-marker",
                       "private-echo-marker", "private-plan-marker", "invalid-account-marker"):
            self.assertNotIn(secret, dumped)

    def test_due_response_account_rejection_replaces_prior_fact_without_adding_samples(self):
        cred = self.cred()
        adapter = SimpleNamespace(VENDOR="openai", discover=lambda: [cred], read=openai.read, role=openai.role)
        for echo, why in (("workspace-b", "response-account-mismatch"), ([], "response-account-invalid")):
            for have_history in (False, True):
                with self.subTest(echo=echo, history=have_history):
                    directory = self.tmp / f"cache-{why}-{have_history}"
                    cache.through(adapter, max_age=300, clock=lambda: NOW,
                                  get=self.up(Answer(self.BODY, 200, None)), directory=directory)
                    path = directory / "openai.json"
                    prior = json.loads(path.read_text())
                    self.assertEqual(prior["readings"][0]["limits"][0]["used_at_least"], .17)
                    if not have_history:
                        prior["history"] = {}
                        path.write_text(json.dumps(prior))
                    before = prior["history"]
                    calls_before = len(self.calls)
                    rejected = dict(self.BODY, account_id=echo, plan_type="wrong-plan",
                                    rate_limit={"primary_window": {"used_percent": 83, "limit_window_seconds": 18000,
                                                                   "reset_at": int((NOW + timedelta(hours=2)).timestamp())}})
                    [got] = cache.through(adapter, max_age=300, clock=lambda: NOW + timedelta(minutes=10),
                                          get=self.up(Answer(rejected, 200, None)), directory=directory)
                    self.assertEqual(len(self.calls), calls_before + 1, "the read must actually be due")
                    self.assert_neutral(got, why)
                    self.assertNotIn(got["why"], cache.TRANSIENT)
                    after = json.loads(path.read_text())
                    self.assertEqual(after["history"], before)
                    self.assert_neutral(after["readings"][0], why)

    def test_fresh_workspace_cache_still_bypasses_binding_checks_as_a_known_limitation(self):
        cred = self.cred()
        adapter = SimpleNamespace(VENDOR="openai", discover=lambda: [cred], read=openai.read)
        directory = self.tmp / "fresh-cache"
        cache.through(adapter, max_age=300, clock=lambda: NOW,
                      get=self.up(Answer(self.BODY, 200, None)), directory=directory)
        [got] = cache.through(adapter, max_age=300, clock=lambda: NOW + timedelta(seconds=60),
                              get=self.up(Answer(dict(self.BODY, account_id="workspace-b"), 200, None)),
                              directory=directory)
        self.assertEqual((len(self.calls), got["status"], got["limits"][0]["used_at_least"]), (1, "ok", .17))


class CodexSessionLog(Base):
    def setUp(self):
        super().setUp()
        self.codex = self.tmp / "codex"
        (self.codex / "sessions" / "2026").mkdir(parents=True)
        (self.codex / "auth.json").write_text(json.dumps({"tokens": {"access_token": "t", "account_id": "acct"}}))
        os.utime(self.codex / "auth.json", (NOW.timestamp() - 3600,) * 2)
        p = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.codex)})
        p.start()
        self.addCleanup(p.stop)

    def log(self, name, events):
        self.log_in(self.codex, name, events)

    def log_in(self, home, name, events):
        d = home / "sessions" / "2026"
        d.mkdir(parents=True, exist_ok=True)
        f = d / name
        f.write_text("\n".join(json.dumps({"timestamp": at.isoformat().replace("+00:00", "Z"),
                                           "type": "event_msg",
                                           "payload": {"type": "token_count", "rate_limits": snap}})
                               for at, snap in events))
        os.utime(f, (NOW.timestamp(),) * 2)

    def codex_home(self, name, account, token="t"):
        d = self.home / name
        d.mkdir()
        (d / "auth.json").write_text(json.dumps({"tokens": {"access_token": token, "account_id": account}}))
        os.utime(d / "auth.json", (NOW.timestamp() - 3600,) * 2)
        return d

    def snap(self, limit_id, pct, name=None):
        return {"limit_id": limit_id, "limit_name": name,
                "primary": {"used_percent": pct, "window_minutes": 10080,
                            "resets_at": int((NOW + timedelta(days=3)).timestamp())}, "secondary": None}

    def test_limits_logged_in_separate_files_join_into_one_reading(self):
        self.log("a.jsonl", [(NOW - timedelta(minutes=5), self.snap("codex", 26.0))])
        self.log("b.jsonl", [(NOW - timedelta(minutes=1), self.snap("base_model_inference", 3.0, "gpt-reserve"))])
        (r,) = openai.local(NOW)
        self.assertEqual({l["name"]: l["used_at_least"] for l in r["limits"]}, {"codex": 0.26, "gpt-reserve": 0.03})
        self.assertEqual(r["taken_at"], (NOW - timedelta(minutes=5)).isoformat(), "as old as its oldest part")

    def test_only_the_tail_of_a_long_log_is_read_and_its_cut_line_is_dropped(self):
        events = [(NOW - timedelta(minutes=50 - i), self.snap("codex", float(i))) for i in range(40)]
        self.log("a.jsonl", events)
        size = (self.codex / "sessions" / "2026" / "a.jsonl").stat().st_size
        with mock.patch.object(openai, "TAIL", size // 4), \
             mock.patch.object(openai.json, "loads", wraps=json.loads) as parsed:
            (r,) = openai.local(NOW)
        self.assertEqual(r["limits"][0]["used_at_least"], 0.39)
        self.assertLess(parsed.call_count, 15, "the head of the log was never parsed")

    def test_no_reading_without_the_main_limit(self):
        self.log("b.jsonl", [(NOW - timedelta(minutes=1), self.snap("base_model_inference", 3.0, "gpt-reserve"))])
        self.assertEqual(openai.local(NOW), [])

    def test_events_from_before_the_current_sign_in_are_ignored(self):
        self.log("a.jsonl", [(NOW - timedelta(hours=2), self.snap("codex", 90.0))])
        self.assertEqual(openai.local(NOW), [])

    def test_a_second_home_is_a_second_account_and_its_logs_are_its_own(self):
        second = self.codex_home(".codex-2", "acct-2")
        self.log_in(second, "a.jsonl", [(NOW - timedelta(minutes=2), self.snap("codex", 70.0))])
        self.log("a.jsonl", [(NOW - timedelta(minutes=5), self.snap("codex", 26.0))])
        self.assertEqual([c.account for c in openai.discover()], ["acct", "acct-2"])
        got = {r["account"]: r["limits"][0]["used_at_least"] for r in openai.local(NOW)}
        self.assertEqual(got, {"acct": 0.26, "acct-2": 0.7})

    def test_a_non_numeric_sibling_is_not_a_codex_home(self):
        for name in (".codex-confine-6e_0r7ft", ".codex-old", ".codex-backup"):
            self.codex_home(name, "acct-other")
        self.assertEqual(openai.data_homes(), [self.codex])
        self.assertEqual([c.account for c in openai.discover()], ["acct"])

    def test_slots_sort_numerically_past_nine(self):
        self.codex_home(".codex-10", "ten")
        self.codex_home(".codex-2", "two")
        self.assertEqual([p.name for p in openai.data_homes()],
                         ["codex", ".codex-2", ".codex-10"])

    def test_a_slot_pointed_at_by_codex_home_is_not_listed_twice(self):
        slot = self.codex_home(".codex-2", "acct-2")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(slot)}):
            self.assertEqual(openai.data_homes(), [slot])

    def test_one_account_signed_into_two_homes_is_one_credential_on_the_live_token(self):
        def jwt(exp):
            def part(value):
                return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
            return f"{part({'alg': 'none'})}.{part({'exp': exp})}.sig"
        live = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        dead = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp())
        (self.codex / "auth.json").write_text(json.dumps(
            {"tokens": {"access_token": jwt(dead), "account_id": "acct"}}))
        self.codex_home(".codex-2", "acct", token=jwt(live))
        self.assertEqual([(c.account, c.secret["access_token"]) for c in openai.discover()],
                         [("acct", jwt(live))])

    def test_names_label_each_home(self):
        self.codex_home(".codex-2", "acct-2")
        self.assertEqual(openai.names(), {"acct": ["codex"], "acct-2": ["codex-2"]})


if __name__ == "__main__":
    unittest.main()


class ZaiRoutesCache(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(zai, "discover", return_value=[Credential("a", {"key": "fixture-key"})])
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(zai, "whoami", return_value=(None, None))
        p.start()
        self.addCleanup(p.stop)

    def test_usage_backoff_binds_routes(self):
        get = self.up(Answer(None, 429, "http-429", NOW + timedelta(minutes=5)))
        cache.through(zai, max_age=0, clock=lambda: NOW, get=get)
        [got] = cache.routes_through(zai, max_age=0, clock=lambda: NOW, get=get)
        self.assertEqual(self.calls, [zai.URL])
        self.assertEqual((got["status"], got["why"]), ("refused", "http-429"))

    def test_fresh_quota_is_shared_by_usage_and_route_reads(self):
        body = {"success": True, "data": {"limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 0}]}}
        get = self.up(Answer(body, 200, None))
        with mock.patch.object(zai, "names", return_value={"a": ["glm-alias"]}):
            for reader in (cache.through, cache.routes_through, cache.routes_through):
                [got] = reader(zai, max_age=300, clock=lambda: NOW, get=get)
                self.assertEqual(got["names"], ["glm-alias"])
        self.assertEqual(self.calls, [zai.URL])
        self.assertEqual((got["status"], got["why"], got["routes"]),
                         ("unread", "model-routes-unavailable", []))
        self.assertEqual(json.loads((cache.default_dir() / "zai.json").read_text())["readings"][0]["status"], "ok")


class RoutesCache(Base):
    def adapter(self):
        return SimpleNamespace(VENDOR="opencode", discover=lambda: [Credential("acct-1", {"key": "k"})],
                               models=opencode.models)

    def test_route_names_are_current_on_cache_hits_and_not_persisted(self):
        adapter = self.adapter()
        current = {"acct-1": ["first-alias"]}
        adapter.names = lambda: current
        get = self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None))
        for alias in ("first-alias", "renamed-alias"):
            current["acct-1"] = [alias]
            [got] = cache.routes_through(adapter, max_age=600, clock=lambda: NOW, get=get)
            self.assertEqual(got["names"], [alias])
        self.assertEqual(len(self.calls), 1)
        cached = (cache.default_dir() / "opencode.routes.json").read_text()
        self.assertNotIn("alias", cached)

    def test_a_fresh_routes_read_answers_without_asking_again(self):
        got = cache.routes_through(self.adapter(), max_age=600, clock=lambda: NOW,
                                   get=self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None)))
        self.assertEqual([r["id"] for r in got[0]["routes"]], ["glm-5.3"])
        again = cache.routes_through(self.adapter(), max_age=600, clock=lambda: NOW,
                                     get=self.up(Answer(None, 403, "http-403")))
        self.assertEqual((self.calls, again[0]["status"]), (["https://opencode.ai/zen/go/v1/models"], "ok"))

    def test_an_expired_throttled_read_keeps_the_last_good_list(self):
        cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW,
                             get=self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None)))
        got = cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW + timedelta(hours=2),
                                   get=self.up(Answer(None, 429, "http-429")))
        self.assertEqual((got[0]["status"], [r["id"] for r in got[0]["routes"]]), ("ok", ["glm-5.3"]))

    def test_an_expired_read_without_a_subscription_is_news_and_replaces(self):
        cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW,
                             get=self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None)))
        got = cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW + timedelta(hours=2),
                                   get=self.up(Answer(None, 403, "http-403")))
        self.assertEqual((got[0]["status"], got[0]["why"], got[0]["routes"]),
                         ("unread", "no-subscription", []))

    def test_a_throttled_first_read_holds_every_caller_off(self):
        got = cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW,
                                   get=self.up(Answer(None, 429, "http-429")))
        self.assertEqual((got[0]["status"], got[0]["why"]), ("refused", "http-429"))
        until = datetime.fromisoformat(got[0]["retry_until"])
        self.assertGreaterEqual(until - NOW, cache.MIN_BACKOFF)
        again = cache.routes_through(self.adapter(), max_age=0, clock=lambda: NOW + timedelta(minutes=2),
                                     get=self.up(Answer(None, 429, "http-429")))
        self.assertEqual(len(self.calls), 1, "a backing-off refusal must not be re-asked")


class RoutesCli(Base):
    def test_zai_routes_keep_each_keys_meter_without_claiming_models(self):
        from unlimited import catalog, transport
        creds = [Credential("credit-account", {"key": "credit-key"}),
                 Credential("token-account", {"key": "token-key", "host": "open.bigmodel.cn",
                                              "organization": "org", "project": "project"})]
        seen = []

        def get(url, headers, now):
            seen.append((url, headers))
            kind = "CREDIT_LIMIT" if headers["Authorization"] == "Bearer credit-key" else "TOKENS_LIMIT"
            return Answer({"success": True, "data": {"limits": [
                {"type": kind, "unit": 3, "number": 5, "percentage": 0}]}}, 200, None)

        with mock.patch.object(zai, "discover", return_value=creds), \
                mock.patch.object(zai, "whoami", return_value=(None, None)), \
                mock.patch.object(zai, "names", return_value={"credit-account": ["credit-alias"]}), \
                mock.patch.object(transport, "get", get), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "config"),
                                             "XDG_DATA_HOME": str(self.tmp / "data")}):
            for args in (["routes", "--vendor", "zai", "--json"], ["routes", "--json"]):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    try:
                        self.assertEqual(cli.main(args), 0)
                    except SystemExit as error:
                        self.fail(f"zai routes must be readable, exited {error.code}")
                rows = [r for r in json.loads(buf.getvalue()) if r["vendor"] == "zai"]
                self.assertEqual({r["account"] for r in rows}, {c.account for c in creds})
                for r in rows:
                    self.assertEqual((r["status"], r["why"], r["routes"]),
                                     ("unread", "model-routes-unavailable", []))
                    factor = 2 if r["account"] == "credit-account" else 3
                    if r["account"] == "credit-account":
                        self.assertIn("zai/credit-alias", r["policy_keys"])
                    self.assertEqual({s["factor"] for s in r["steering"]["rates"]}, {factor})
                    self.assertEqual(r["steering"]["rates_source"], "unlimited-catalog")
                    self.assertTrue(r["steering"]["rates_from"])
                    self.assertTrue(r["steering"]["rates_to"])
            self.assertNotIn("zai", catalog.read_discovered())
        self.assertEqual(seen[0], (zai.URL, {"Authorization": "Bearer credit-key"}))
        self.assertEqual(seen[1], ("https://open.bigmodel.cn/api/monitor/usage/quota/limit?type=2",
                                  {"Authorization": "Bearer token-key", "Bigmodel-Organization": "org",
                                   "Bigmodel-Project": "project"}))
        self.assertTrue(all("/quota/limit" in url for url, _ in seen))

    def test_woyo_vendor_filter_applies_before_or_after_the_routes_command(self):
        calls = []

        def routes(adapter, **kwargs):
            calls.append(adapter.VENDOR)
            self.assertEqual(adapter.VENDOR, "woyo", "a filtered read must not query another vendor")
            return [{"vendor": "woyo", "account": "fixture", "status": "ok",
                     "routes": [{"id": "glm-5.3-flash", "dispatchable": True}]}]

        with mock.patch.object(cache, "routes_through", routes), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.tmp / "config")}):
            for args in (["--vendor", "woyo", "routes", "--json"],
                         ["routes", "--vendor", "woyo", "--json"]):
                with self.subTest(args=args):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        self.assertEqual(cli.main(args), 0)
                    self.assertEqual([r["vendor"] for r in json.loads(buf.getvalue())], ["woyo"])
        self.assertEqual(calls, ["woyo", "woyo"])

    def test_routes_prints_each_accounts_plan_models_as_json(self):
        from unlimited import transport
        body = Answer({"data": [{"id": "glm-5.3"}]}, 200, None)
        with mock.patch.object(opencode, "discover", lambda: [Credential("acct-1", {"key": "k"})]), \
                mock.patch.object(transport, "get", self.up(body)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli.main(["routes", "--json"]), 0)
        (got,) = json.loads(buf.getvalue())
        self.assertEqual((got["vendor"], got["account"], got["status"]), ("opencode", "acct-1", "ok"))
        self.assertEqual([r["id"] for r in got["routes"]], ["glm-5.3"])
        self.assertTrue(got["taken_at"])

    def test_a_refused_run_keeps_what_discovery_already_recorded(self):
        from unlimited import catalog as cat
        import pathlib
        d = pathlib.Path(scratch.mkdtemp())
        with mock.patch.object(opencode, "discover", lambda: [Credential("acct-1", {"key": "k"})]), \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(d)}):
            from unlimited import transport
            with mock.patch.object(transport, "get", self.up(Answer({"data": [{"id": "glm-5.3"}]}, 200, None))):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(["routes", "--max-age", "0", "--json"]), 0)
            self.assertEqual(cat.read_discovered(), {"opencode": ["glm-5.3"]})
            with mock.patch.object(transport, "get", self.up(Answer(None, 403, "http-403"))):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(["routes", "--max-age", "0", "--json"]), 0)
            self.assertEqual(cat.read_discovered(), {"opencode": ["glm-5.3"]},
                             "a vendor this run could not read keeps its recorded discovery")

    def test_two_accounts_of_one_vendor_union_their_plans_into_one_entry(self):
        from unlimited import catalog as cat
        import pathlib
        d = pathlib.Path(scratch.mkdtemp())
        two = [Credential("acct-1", {"key": "k1"}), Credential("acct-2", {"key": "k2"})]
        plans = {Credential("acct-1", {"key": "k1"}).secret["key"]: {"data": [{"id": "glm-5.3"}]},
                 Credential("acct-2", {"key": "k2"}).secret["key"]: {"data": [{"id": "minimax-m3"}]}}
        def get(url, headers, now):
            self.calls.append(url)
            return Answer(plans[headers["Authorization"].split()[-1]], 200, None)
        with mock.patch.object(opencode, "discover", lambda: two),                 mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(d)}):
            from unlimited import transport
            with mock.patch.object(transport, "get", get):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(["routes", "--max-age", "0", "--json"]), 0)
        self.assertEqual(cat.read_discovered(d / "unlimited" / "discovered.json"),
                         {"opencode": ["glm-5.3", "minimax-m3"]})

    def test_a_vendor_scoped_run_keeps_the_other_vendors_recorded_discovery(self):
        from unlimited import catalog as cat
        import pathlib
        d = pathlib.Path(scratch.mkdtemp())
        cat.write_discovered({"opencode": ["glm-5.3"]}, d / "discovered.json")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(d)}):
            from unlimited import transport
            with mock.patch.object(transport, "get", self.up(Answer(None, 403, "http-403"))):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli.main(["routes", "--vendor", "commandcode",
                                               "--max-age", "0", "--json"]), 0)
        self.assertEqual(cat.read_discovered(d / "discovered.json"), {"opencode": ["glm-5.3"]})

    def test_a_body_whose_data_is_not_a_list_reads_empty_not_crashing(self):
        for adapter in (opencode, commandcode):
            got = adapter.models(Credential("a", {"key": "k"}), NOW,
                                 self.up(Answer({"data": None}, 200, None)))
            self.assertEqual((got["status"], got["routes"]), ("ok", []), adapter.VENDOR)
