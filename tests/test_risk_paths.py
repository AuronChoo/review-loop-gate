"""Path rules (risk_paths + path_rules.json): every shipped rule, the glob syntax, caller extensions."""

import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops" / "review-loop-gate"))

from review_loop_gate import risk_paths as rp  # noqa: E402
from review_loop_gate import sweep  # noqa: E402


def cls(*paths, rules=None):
    return rp.classify(list(paths), rules)


def rules_hit(*paths, rules=None):
    return sorted({h["rule"] for h in cls(*paths, rules=rules)["hits"]})


# rule id -> (paths that must hit it, at several depths, and paths that must not)
CASES = {
    "workflows": (
        [".github/workflows/ci.yml", ".github/workflows/nested/x.yaml", ".github/actions/setup/action.yml", ".GitHub/Workflows/ci.yml"],
        ["workflows/ci.yml", "docs/.github/workflows/ci.yml", ".github/workflows.md"],
    ),
    "review_gate_rules": (
        ["ops/review-loop-gate/run_gate.py", "ops/review-loop-gate/review_loop_gate/path_rules.json", ".github/labeler.yml",
         ".github/review-loop.yml", "CODEOWNERS", "docs/CODEOWNERS", ".github/CODEOWNERS"],
        ["ops/review-loop-gate-notes.md", "src/labeler.yml", "CODEOWNERS.md"],
    ),
    "db_migration": (
        ["migrations/0001_init.sql", "app/db/migrations/0002.py", "services/a/b/migration/x.sql", "db/migrate/20260101_add.rb",
         "backend/alembic/versions/abc.py", "prisma/migrations/2026/migration.sql", "Migrations/001.sql"],
        ["src/migrations.py", "docs/migrating.md", "src/migrationsx/a.sql"],
    ),
    "public_api_contract": (
        ["openapi.yaml", "api/openapi.v2.json", "spec/swagger.yml", "proto/user/v1/user.proto", "schema/api.graphql",
         "src/public-api/handlers.go", "src/api/public/v1.ts"],
        ["src/api/internal/x.ts", "docs/openapi.md", "src/protocol.py"],
    ),
    "auth_contract": (
        ["src/auth/session.py", "pkg/authz/policy.go", "services/oauth/callback.ts", "lib/sso/saml.py", "a/b/oidc/c.py"],
        ["src/author/name.py", "src/authors.md", "docs/oauth.md"],
    ),
    "prod_deploy": (
        ["deploy/run.sh", "infra/deployment/x.yaml", "config/prod/app.env.yaml", "charts/helm/values.yaml", "k8s/svc.yaml",
         "wrangler.toml", "site/wrangler.toml", "app.yaml", "cloudbuild.prod.yaml", "fly.toml"],
        ["src/deployer.py", "docs/production-notes.md", "src/prodigy/x.py"],
    ),
    "cloud_iac": (
        ["terraform/main.tf", "envs/prod/vars.tfvars", "modules/net/main.tf", "x/terraform/README.md", ".terraform.lock.hcl",
         "gcp/iam/roles.yaml", "stack.tf.json"],
        ["src/tfidf.py", "docs/terraforming.md", "src/iamb.py"],
    ),
    "secrets": (
        [".env", "app/.env", ".env.production", "config/secrets/db.yaml", "certs/server.pem", "keys/id.key", ".sops.yaml"],
        ["src/environment.py", "docs/secrets.md", "src/keyboard.py"],
    ),
    "billing": (
        ["billing/plans.py", "src/billing/invoice.ts", "ops/budgets/alerts.yaml"],
        ["src/bill.py", "docs/billing.md"],
    ),
    "hardware_flash": (
        ["firmware/main.c", "devices/x/firmware/boot.c", "tools/flash/flash.sh", "platformio.ini", "dev/sdkconfig",
         "sdkconfig.defaults", "partitions_custom.csv"],
        ["src/flashcard.py", "docs/firmware.md", "src/flashy/x.py"],
    ),
    "infra": (
        [".github/dependabot.yml", "ops/scripts/x.sh", "infra/net/x.yaml", "Dockerfile", "svc/Dockerfile.dev", "api.Dockerfile",
         "docker-compose.yml", "docker-compose.override.yaml", "compose.yaml", ".devcontainer/devcontainer.json"],
        ["src/ops.py", "docs/infra.md", "src/dockerfile_parser.py"],
    ),
}


class ShippedRules(unittest.TestCase):
    def test_file_loads_and_every_rule_has_cases(self):
        rules = rp.load_rules()
        self.assertEqual(sorted(r.id for r in rules), sorted(CASES))
        data = json.loads(pathlib.Path(rp.RULES_FILE).read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], rp.SCHEMA)

    def test_every_rule_positive_and_negative(self):
        for rule_id, (hits, misses) in CASES.items():
            for path in hits:
                self.assertIn(rule_id, rules_hit(path), path)
            for path in misses:
                self.assertNotIn(rule_id, rules_hit(path), path)

    def test_l3_and_infra_flags_follow_the_rule(self):
        by_id = {r.id: r for r in rp.load_rules()}
        for rule_id, (hits, _misses) in CASES.items():
            c = cls(hits[0])
            if by_id[rule_id].tier == "L3":
                self.assertTrue(c["l3"], rule_id)
            if by_id[rule_id].infra:
                self.assertTrue(c["infra"], rule_id)
        self.assertEqual(cls("Dockerfile"), {"l3": False, "infra": True, "hits": cls("Dockerfile")["hits"]})
        self.assertFalse(cls("db/migrations/1.sql")["infra"])

    def test_ordinary_changes_are_not_l3_or_infra(self):
        for path in ("README.md", "docs/guide.md", "src/app.py", "tests/test_app.py", "scripts/dev_seed.py",
                     "package.json", "requirements.txt", "src/features/cart/checkout.ts", "Makefile"):
            c = cls(path)
            self.assertFalse(c["l3"], path)
            self.assertFalse(c["infra"], path)
            self.assertEqual(c["hits"], [], path)

    def test_mixed_pr_resolves_to_l3(self):
        c = cls("src/app.py", "docs/x.md", "db/migrations/0003.sql")
        self.assertTrue(c["l3"])
        self.assertEqual([h["path"] for h in c["hits"]], ["db/migrations/0003.sql"])

    def test_path_hitting_several_rules_lists_each(self):
        self.assertEqual(rules_hit(".github/workflows/ci.yml"), ["infra", "workflows"])
        self.assertEqual(rules_hit("infra/terraform/prod/main.tf"), ["cloud_iac", "infra", "prod_deploy"])

    def test_non_strings_and_empty_are_ignored(self):
        self.assertEqual(cls(None, 3, "", {"a": 1})["hits"], [])

    def test_summarize_one_line_per_rule(self):
        lines = rp.summarize(cls("db/migrations/1.sql", "db/migrations/2.sql", "Dockerfile")["hits"])
        self.assertEqual(lines, ["db_migration (L3): db/migrations/1.sql", "infra: Dockerfile"])


class Renames(unittest.TestCase):
    def test_previous_name_counts(self):
        facts = {"files": ["archive/0001.sql"], "previous_files": ["migrations/0001.sql"]}
        self.assertEqual(rp.changed_paths(facts), ["archive/0001.sql", "migrations/0001.sql"])
        self.assertTrue(cls(*rp.changed_paths(facts))["l3"])

    def test_rename_into_l3_counts(self):
        facts = {"files": [".github/workflows/new.yml"], "previous_files": ["docs/old.yml"]}
        self.assertTrue(cls(*rp.changed_paths(facts))["l3"])

    def test_sweep_tier_uses_previous_names(self):
        self.assertEqual(sweep.tier_of({"files": ["a.sql"], "previous_files": ["migrations/a.sql"]}, 2), 3)
        self.assertEqual(sweep.tier_of({"files": ["src/a.py"], "previous_files": ["src/b.py"]}, 2), 2)


class Syntax(unittest.TestCase):
    def match(self, pattern, path):
        return rp.compile_pattern(pattern).fullmatch(path) is not None

    def test_star_stays_in_one_segment(self):
        self.assertTrue(self.match("src/*.py", "src/a.py"))
        self.assertFalse(self.match("src/*.py", "src/x/a.py"))

    def test_double_star_spans_directories(self):
        self.assertTrue(self.match("src/**/a.py", "src/a.py"))
        self.assertTrue(self.match("src/**/a.py", "src/x/y/a.py"))
        self.assertTrue(self.match("src/**", "src/x/y/a.py"))

    def test_bare_name_matches_at_any_depth(self):
        self.assertTrue(self.match("*.tf", "main.tf"))
        self.assertTrue(self.match("*.tf", "a/b/c/main.tf"))

    def test_trailing_slash_is_a_directory(self):
        self.assertTrue(self.match("tools/flasher/", "tools/flasher/a/b.c"))
        self.assertFalse(self.match("tools/flasher/", "tools/flasher.c"))
        self.assertFalse(self.match("tools/flasher/", "x/tools/flasher/a.c"))

    def test_anchored_at_root(self):
        self.assertTrue(self.match(".github/labeler.yml", ".github/labeler.yml"))
        self.assertFalse(self.match(".github/labeler.yml", "x/.github/labeler.yml"))

    def test_question_mark_and_case(self):
        self.assertTrue(self.match("v?.sql", "V1.SQL"))
        self.assertFalse(self.match("v?.sql", "v10.sql"))

    def test_bad_patterns_refused(self):
        for bad in ("", "  ", "/abs/path", "a/../b", "a[0-9]", "{a,b}", "a\\b", "x\x00", "*", "**", "**/", "*/", "a" * 201, None, 3):
            with self.assertRaises(rp.ConfigError, msg=repr(bad)):
                rp.compile_pattern(bad)

    def test_regex_metacharacters_are_literal(self):
        self.assertTrue(self.match("a+b(c).txt", "a+b(c).txt"))
        self.assertFalse(self.match("a.b", "axb"))


class CallerRules(unittest.TestCase):
    def test_extra_l3_paths_add_a_rule(self):
        rules = rp.ruleset("services/payments/, tools/flasher/\n*.lock-secret")
        self.assertTrue(cls("services/payments/api.py", rules=rules)["l3"])
        self.assertTrue(cls("x/y.lock-secret", rules=rules)["l3"])
        self.assertEqual(rules_hit("tools/flasher/a.c", rules=rules), ["caller_l3"])
        self.assertFalse(cls("services/search/api.py", rules=rules)["l3"])

    def test_extra_infra_paths_only_label(self):
        rules = rp.ruleset("", "scripts/release/")
        c = cls("scripts/release/tag.sh", rules=rules)
        self.assertFalse(c["l3"])
        self.assertTrue(c["infra"])

    def test_caller_cannot_remove_shipped_rules(self):
        rules = rp.ruleset("custom/")
        self.assertTrue(cls(".github/workflows/x.yml", rules=rules)["l3"])
        self.assertEqual(len(rules), len(rp.load_rules()) + 1)

    def test_bad_caller_pattern_and_too_many(self):
        with self.assertRaises(rp.ConfigError):
            rp.ruleset("ok/, ../escape")
        with self.assertRaises(rp.ConfigError):
            rp.ruleset(",".join("p%d/" % i for i in range(rp.MAX_EXTRA + 1)))

    def test_empty_caller_values_add_nothing(self):
        self.assertEqual(len(rp.ruleset(" , \n", "")), len(rp.load_rules()))

    def test_sweep_config_carries_caller_paths(self):
        cfg = sweep.Config("alpha", l3_paths="services/payments/")
        self.assertEqual(sweep.tier_of({"files": ["services/payments/a.py"]}, 2, cfg.rules), 3)
        with self.assertRaises(sweep.ConfigError):
            sweep.Config("alpha", l3_paths="/abs")


class RulesDocument(unittest.TestCase):
    def doc(self, rules):
        return json.dumps({"schema": rp.SCHEMA, "rules": rules})

    def test_validation(self):
        good = {"id": "x", "tier": "L3", "infra": False, "paths": ["x/"]}
        self.assertEqual(len(rp.load_rules(self.doc([good]))), 1)
        bad_docs = [
            "not json",
            json.dumps({"schema": "other", "rules": []}),
            json.dumps({"schema": rp.SCHEMA}),
            self.doc([good, good]),
            self.doc([dict(good, id="caller_l3")]),
            self.doc([dict(good, id="Bad-Id")]),
            self.doc([dict(good, tier="L2")]),
            self.doc([dict(good, infra="yes")]),
            self.doc([dict(good, paths=[])]),
            self.doc([dict(good, tier=None, infra=False)]),
            self.doc([dict(good, paths=["../x"])]),
            self.doc(["not an object"]),
        ]
        for text in bad_docs:
            with self.assertRaises(rp.ConfigError, msg=text):
                rp.load_rules(text)


class Allowlist(unittest.TestCase):
    def test_off_when_every_list_is_empty(self):
        self.assertFalse(rp.allowlist())
        self.assertFalse(rp.allowlist(" ", ",\n", ""))
        self.assertTrue(rp.allowlist(l2_paths="src/"))

    def test_path_tier_is_highest_matching_list_else_l3(self):
        allow = rp.allowlist("docs/,*.md", "tests/", "src/,docs/api/")
        self.assertEqual(allow.path_tier("docs/guide.md"), 0)
        self.assertEqual(allow.path_tier("docs/api/x.txt"), 2)
        self.assertEqual(allow.path_tier("tests/t.py"), 1)
        self.assertEqual(allow.path_tier("lib/x.py"), 3)
        self.assertEqual(allow.classify(["docs/a.txt", "tests/t.py"]), {"tier": 1, "unlisted": []})
        self.assertEqual(allow.classify(["docs/a.txt", "lib/x.py", "lib/x.py"]), {"tier": 3, "unlisted": ["lib/x.py"]})
        self.assertEqual(allow.classify([]), {"tier": None, "unlisted": []})

    def test_tier_of_with_allowlist(self):
        allow = rp.allowlist(l1_paths="tests/")
        self.assertEqual(sweep.tier_of({"files": ["tests/a.py"]}, 3, allow=allow), 1)
        self.assertEqual(sweep.tier_of({"files": ["tests/a.py"], "labels": ["risk:L0"]}, 3, allow=allow), 1)
        self.assertEqual(sweep.tier_of({"files": ["tests/a.py"], "labels": ["risk:L2"]}, 3, allow=allow), 2)
        self.assertEqual(sweep.tier_of({"files": ["lib/a.py"], "labels": ["risk:L0"]}, 0, allow=allow), 3)
        # allowlist off: the label still sets the base, lower included
        self.assertEqual(sweep.tier_of({"files": ["lib/a.py"], "labels": ["risk:L0"]}, 3, allow=rp.allowlist()), 0)


if __name__ == "__main__":
    unittest.main()
