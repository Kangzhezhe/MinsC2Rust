import sys
import unittest
import hashlib
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from pipeline.module_revision import ModuleSourceRepository
from utils import build_rust_ast_inventory


class ModuleSourceRepositoryTest(unittest.TestCase):
    def test_commit_allows_equivalent_use_tree_regrouping(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered(
            {
                "3dsloader": "\n".join(
                    [
                        "use std::io::Read;",
                        "use std::io::Seek;",
                        "use std::io::SeekFrom;",
                        "pub fn load() {}",
                    ]
                )
            }
        )

        result = repository.commit_candidate(
            {
                "3dsloader": "\n".join(
                    [
                        "use std::io::{Read, Seek, SeekFrom};",
                        "pub fn load() {}",
                    ]
                )
            },
            origin="translation",
        )

        self.assertTrue(result.ok, result.message)

    def test_commit_rejects_missing_use_binding_after_regrouping(self):
        repository = ModuleSourceRepository()
        original = {
            "src": "\n".join(
                [
                    "use std::io::{Read, Seek, SeekFrom};",
                    "pub fn load() {}",
                ]
            )
        }
        repository.initialize_from_rendered(original)

        result = repository.commit_candidate(
            {
                "src": "\n".join(
                    [
                        "use std::io::{Read, SeekFrom};",
                        "pub fn load() {}",
                    ]
                )
            },
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("UseBinding", result.message)
        self.assertIn("path=std::io::Seek", result.message)
        self.assertEqual(repository.snapshot(), original)

    def test_verified_roundtrip_commit_allows_removed_private_use_binding(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered(
            {
                "tokenizer": "\n".join(
                    [
                        "use std::io::{self, BufRead, BufReader};",
                        "pub fn tokenize() {}",
                    ]
                )
            }
        )

        result = repository.commit_candidate(
            {
                "tokenizer": "\n".join(
                    [
                        "use std::io::{BufRead, BufReader};",
                        "pub fn tokenize() {}",
                    ]
                )
            },
            allow_private_use_binding_deletions=True,
            origin="blackbox_backfill",
        )

        self.assertTrue(result.ok, result.message)
        self.assertNotIn("self", repository.snapshot()["tokenizer"])

    def test_verified_roundtrip_commit_still_rejects_removed_public_use_binding(self):
        repository = ModuleSourceRepository()
        original = {
            "api": "pub use std::io::{self, Read};\npub fn run() {}\n",
        }
        repository.initialize_from_rendered(original)

        result = repository.commit_candidate(
            {
                "api": "pub use std::io::Read;\npub fn run() {}\n",
            },
            allow_private_use_binding_deletions=True,
            origin="blackbox_backfill",
        )

        self.assertFalse(result.ok)
        self.assertIn("UseBinding", result.message)
        self.assertEqual(repository.snapshot(), original)

    def test_commit_allows_exact_explicit_ast_item_deletion(self):
        original = "\n".join(
            [
                "#[derive(Clone)]",
                "pub struct Item;",
                "impl Clone for Item { fn clone(&self) -> Self { Item } }",
            ]
        )
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"src": original})
        impl_item = next(
            item
            for item in build_rust_ast_inventory(original)
            if item.item_type == "Impl"
        )
        canonical_hash = hashlib.sha256(
            f"{impl_item.item_type}:{impl_item.canonical}".encode("utf-8")
        ).hexdigest()

        result = repository.commit_candidate(
            {"src": "#[derive(Clone)]\npub struct Item;\n"},
            allowed_item_deletions={
                "src": [
                    {
                        "item_type": "Impl",
                        "scope": "",
                        "name": "Clone for Item",
                        "canonical_hash": canonical_hash,
                    }
                ]
            },
            origin="translation",
        )

        self.assertTrue(result.ok, result.message)
        self.assertNotIn("impl Clone", repository.snapshot()["src"])

    def test_commit_rejects_implicit_ast_item_deletion(self):
        repository = ModuleSourceRepository()
        original = {
            "raytrace": "\n".join(
                [
                    "pub struct Material { pub id: u32 }",
                    "pub struct Light { pub power: f64 }",
                    "pub fn main() {}",
                ]
            )
        }
        repository.initialize_from_rendered(original)

        result = repository.commit_candidate(
            {"raytrace": "pub fn main() {}\n"},
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("implicit AST item deletion", result.message)
        self.assertEqual(repository.snapshot(), original)

    def test_commit_ignores_exact_duplicate_macro_normalization(self):
        duplicate_macro = "thread_local! { }"
        original = "\n\n".join(
            [duplicate_macro, duplicate_macro, "pub fn run() {}"]
        )
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"test": original})

        result = repository.commit_candidate(
            {"test": f"{duplicate_macro}\npub fn run() {{}}\n"},
            origin="translation",
        )

        self.assertTrue(result.ok, result.message)

    def test_commit_still_rejects_different_macro_body_deletion(self):
        original = "\n\n".join(
            [
                "thread_local! { static A: usize = 0; }",
                "thread_local! { static B: usize = 0; }",
                "pub fn run() {}",
            ]
        )
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"test": original})

        result = repository.commit_candidate(
            {
                "test": "thread_local! { static A: usize = 0; }\n"
                "pub fn run() {}\n"
            },
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("implicit AST item deletion", result.message)
        self.assertIn("Macro thread_local", result.message)

    def test_agent_accepted_full_module_authorizes_explicit_item_deletion(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered(
            {
                "src": "pub struct Obsolete;\npub fn replacement() {}\n",
            }
        )
        accepted = {"src": "pub fn replacement() {}\n"}

        result = repository.commit_candidate(
            accepted,
            accepted_sources=accepted,
            origin="cc_mini",
        )

        self.assertTrue(result.ok, result.message)
        self.assertNotIn("Obsolete", repository.snapshot()["src"])

    def test_verified_project_commit_can_authorize_function_identity_deletion(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered(
            {"src": "pub fn obsolete() {}\npub fn run() {}\n"}
        )
        accepted = {"src": "pub fn run() {}\n"}

        result = repository.commit_candidate(
            accepted,
            accepted_sources=accepted,
            allow_function_identity_deletions=True,
            origin="blackbox_backfill",
        )

        self.assertTrue(result.ok, result.message)
        self.assertNotIn("obsolete", repository.snapshot()["src"])

    def test_function_identity_deletion_remains_strict_by_default(self):
        repository = ModuleSourceRepository()
        original = {"src": "pub fn obsolete() {}\npub fn run() {}\n"}
        repository.initialize_from_rendered(original)
        accepted = {"src": "pub fn run() {}\n"}

        result = repository.commit_candidate(
            accepted,
            accepted_sources=accepted,
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("implicit AST function deletion", result.message)
        self.assertEqual(repository.snapshot(), original)

    def test_explicit_function_replacement_does_not_authorize_other_item_deletion(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered(
            {
                "src": "pub struct Required;\npub fn old_name() {}\n",
            }
        )

        result = repository.commit_candidate(
            {"src": "pub fn new_name() {}\n"},
            allowed_function_replacements={"src": 1},
            origin="translation",
        )

        self.assertFalse(result.ok)
        self.assertIn("Required", result.message)

    def test_module_revision_commits_manifest_sections_atomically(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"src": "pub fn run() {}\n"})

        result = repository.commit_candidate(
            {"src": "pub fn run() { println!(\"ok\"); }\n"},
            manifest_sections={
                "dependencies": {"serde": "1"},
                "features": {"default": []},
            },
            origin="cc_mini",
        )

        self.assertTrue(result.ok, result.message)
        self.assertEqual(
            repository.manifest_snapshot()["dependencies"],
            {"serde": "1"},
        )

    def test_agent_accepted_module_overrides_lossy_bucket_render(self):
        repository = ModuleSourceRepository()
        original = {"raytrace": "pub fn main() {}\n"}
        repository.initialize_from_rendered(original)
        accepted = {
            "raytrace": "\n".join(
                [
                    "pub struct Material { pub id: u32 }",
                    "pub struct Light { pub power: f64 }",
                    "pub fn main() {}",
                ]
            )
        }
        lossy_backfill = {
            "raytrace": "pub fn main() {}\n",
        }

        result = repository.commit_candidate(
            lossy_backfill,
            accepted_sources=accepted,
            origin="cc_mini",
        )

        self.assertTrue(result.ok, result.message)
        self.assertEqual(repository.snapshot()["raytrace"], accepted["raytrace"])
        self.assertIn("pub struct Material", repository.snapshot()["raytrace"])

    def test_commit_rejects_stale_parent_revision(self):
        repository = ModuleSourceRepository()
        repository.initialize_from_rendered({"src": "pub fn run() {}\n"})
        stale_parent = repository.metadata()["revision_id"]
        first = repository.commit_candidate(
            {"src": "pub fn run() { println!(\"first\"); }\n"},
            expected_parent_revision_id=stale_parent,
            origin="translation",
        )

        second = repository.commit_candidate(
            {"src": "pub fn run() { println!(\"stale\"); }\n"},
            expected_parent_revision_id=stale_parent,
            origin="translation",
        )

        self.assertTrue(first.ok, first.message)
        self.assertFalse(second.ok)
        self.assertIn("stale module revision", second.message)
        self.assertIn("first", repository.snapshot()["src"])

    def test_legacy_archive_render_creates_unverified_initial_revision(self):
        repository = ModuleSourceRepository()
        rendered = {
            "raytrace": "pub struct Material { pub id: u32 }\n\npub fn main() {}\n",
        }

        revision = repository.initialize_from_rendered(rendered, origin="legacy_checkpoint")

        self.assertEqual(repository.snapshot(), rendered)
        self.assertEqual(revision.number, 1)
        self.assertFalse(revision.verified)
        self.assertEqual(revision.origin, "legacy_checkpoint")
        self.assertEqual(revision.revision_id, repository.metadata()["revision_id"])


if __name__ == "__main__":
    unittest.main()
