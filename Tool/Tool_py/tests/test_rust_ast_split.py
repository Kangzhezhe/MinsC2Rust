import sys
import unittest
from pathlib import Path


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC_ROOT))

from utils import (
    build_rust_ast_inventory,
    extract_non_function_content,
    extract_rust_functions,
    rust_ast_inventories_equivalent,
    split_rust_code_structural,
    split_rust_top_level_items_structural,
)


class RustAstSplitTest(unittest.TestCase):
    def test_lexical_function_split_keeps_outer_attributes_and_doc_comments(self):
        code = """pub const READY: bool = true;

#[cfg(any(
    test,
    feature = "legacy",
))]
#[test]
/// [translation-retired]
/// Reason: The safe API replaces this probe.
/// Caller action: Test the safe API instead.
pub fn legacy_probe() {
    unimplemented!("translation-retired")
}
"""

        functions, spans = extract_rust_functions(code)
        extra = extract_non_function_content(code, spans)

        self.assertIn("#[cfg(any(", functions["legacy_probe"])
        self.assertIn("#[test]", functions["legacy_probe"])
        self.assertIn("/// [translation-retired]", functions["legacy_probe"])
        self.assertNotIn("translation-retired", extra)
        self.assertIn("pub const READY", extra)

    def test_ast_inventory_treats_equivalent_use_tree_grouping_as_equal(self):
        separate = "\n".join(
            [
                "use std::io::Read;",
                "use std::io::Seek;",
                "use std::io::SeekFrom;",
                "pub fn load() {}",
            ]
        )
        grouped = "\n".join(
            [
                "use std::io::{Read, Seek, SeekFrom};",
                "pub fn load() {}",
            ]
        )

        self.assertTrue(rust_ast_inventories_equivalent(separate, grouped))

    def test_ast_inventory_covers_nested_and_associated_rust_items(self):
        source = "\n".join(
            [
                "pub const LIMIT: usize = 4;",
                "pub static READY: bool = true;",
                "pub trait Worker {",
                "    type Output;",
                "    const ID: u32;",
                "    fn run(&self) -> Self::Output;",
                "}",
                "pub struct Job;",
                "impl Worker for Job {",
                "    type Output = i32;",
                "    const ID: u32 = 7;",
                "    fn run(&self) -> i32 { 1 }",
                "}",
                "extern \"C\" { fn foreign_run(value: i32) -> i32; }",
                "macro_rules! make_job { () => { Job }; }",
                "pub mod nested {",
                "    pub enum Mode { Fast, Slow }",
                "    pub fn execute() {}",
                "}",
            ]
        )

        inventory = build_rust_ast_inventory(source)
        identities = {
            (item.item_type, item.scope, item.name)
            for item in inventory
        }

        self.assertIn(("TraitType", "Worker", "Output"), identities)
        self.assertIn(("TraitConst", "Worker", "ID"), identities)
        self.assertIn(("TraitMethod", "Worker", "run"), identities)
        self.assertIn(("ImplType", "Worker for Job", "Output"), identities)
        self.assertIn(("ImplConst", "Worker for Job", "ID"), identities)
        self.assertIn(("ImplMethod", "Worker for Job", "run"), identities)
        self.assertIn(("ForeignFunction", 'extern "C"', "foreign_run"), identities)
        self.assertIn(("Enum", "nested", "Mode"), identities)
        self.assertIn(("Function", "nested", "execute"), identities)

        reformatted = source.replace("pub struct Job;", "/// ignored docs\npub struct Job;")
        self.assertTrue(rust_ast_inventories_equivalent(source, reformatted))

    def test_struct_canonical_form_ignores_formatting_and_trailing_commas(self):
        compact = split_rust_top_level_items_structural(
            "pub struct Material { pub value: i32 }"
        )
        formatted = split_rust_top_level_items_structural(
            "\n".join(
                [
                    "pub struct Material {",
                    "    pub value: i32,",
                    "}",
                ]
            )
        )

        self.assertIsNotNone(compact)
        self.assertIsNotNone(formatted)
        self.assertEqual(compact[0].canonical, formatted[0].canonical)

    def test_ast_top_level_items_are_text_preserving_slices(self):
        code = "\n".join(
            [
                "//! module docs",
                "#![allow(dead_code)]",
                "#[cfg(feature = \"std\")]",
                "pub use crate::prelude::*;",
                "/// Foo docs",
                "#[cfg_attr(feature = \"serde\", derive(serde::Serialize))]",
                "pub struct Foo<T> { value: T }",
                "impl<T> Foo<T>",
                "where",
                "    T: Clone,",
                "{",
                "    pub fn cloned(&self) -> T { self.value.clone() }",
                "}",
                "macro_rules! make_foo { () => { Foo { value: 1 } }; }",
                "pub fn run() -> i32 { 1 }",
            ]
        )

        items = split_rust_top_level_items_structural(code)

        self.assertIsNotNone(items)
        self.assertEqual([item.item_type for item in items], ["Use", "Struct", "Impl", "Macro", "Function"])
        self.assertIn("prelude", items[0].name)
        self.assertEqual(items[1].name, "Foo")
        self.assertIn("Foo", items[2].name)
        self.assertEqual(items[4].name, "run")
        self.assertIn("#[cfg(feature = \"std\")]\npub use crate::prelude::*;", items[0].code)
        self.assertIn("/// Foo docs", items[1].code)
        self.assertIn("#[cfg_attr(feature = \"serde\", derive(serde::Serialize))]", items[1].code)
        self.assertIn("where\n    T: Clone", items[2].code)
        self.assertIn("macro_rules! make_foo", items[3].code)

    def test_ast_split_handles_common_top_level_rust_items(self):
        code = "\n".join(
            [
                "extern crate libc;",
                "use crate::foo::{",
                "    bar,",
                "    baz,",
                "};",
                "pub const LIMIT: usize = 8;",
                "pub static mut COUNT: i32 = 0;",
                "pub type Size = usize;",
                "#[derive(Clone)]",
                "pub struct Node { pub value: i32 }",
                "pub enum Kind { A, B }",
                "pub union Bits { pub i: i32, pub u: u32 }",
                "pub trait Named { fn name(&self) -> &'static str; }",
                "impl Node { pub fn new(value: i32) -> Self { Self { value } } }",
                "macro_rules! make_zero { () => { 0 }; }",
                "pub fn run() -> i32 {",
                "    unsafe { COUNT += 1; }",
                "    LIMIT as i32",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertFalse(split.fallback_used)
        self.assertEqual(set(split.function_content_dict), {"run"})
        self.assertIn("use crate::foo::{", split.non_function_content)
        self.assertIn("bar", split.non_function_content)
        self.assertIn("pub struct Node", split.non_function_content)
        self.assertIn("pub union Bits", split.non_function_content)
        self.assertIn("impl Node", split.non_function_content)
        self.assertIn("macro_rules! make_zero", split.non_function_content)

    def test_ast_split_handles_import_and_function_matrix(self):
        code = "\n".join(
            [
                "#![allow(dead_code)]",
                "pub use crate::prelude::*;",
                "use crate::foo::Bar as RenamedBar;",
                "use crate::glob::*;",
                "#[cfg(feature = \"std\")]",
                "use crate::std_impl::{",
                "    Alpha,",
                "    Beta as RenamedBeta,",
                "};",
                "pub fn plain() {}",
                "#[test]",
                "#[should_panic]",
                "pub fn test_case() { panic!(\"expected\") }",
                "#[allow(clippy::needless_return)]",
                "pub async fn async_fn() -> i32 { 1 }",
                "pub unsafe fn unsafe_fn(ptr: *const i32) -> i32 { unsafe { *ptr } }",
                "pub const fn const_fn(value: usize) -> usize { value + 1 }",
                "#[no_mangle]",
                "pub extern \"C\" fn extern_fn(value: i32) -> i32 { value }",
                "pub fn generic_where<T, E>(value: T) -> Result<T, E>",
                "where",
                "    T: Clone,",
                "    E: Default,",
                "{",
                "    Ok(value.clone())",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertFalse(split.fallback_used)
        self.assertEqual(
            set(split.function_content_dict),
            {
                "plain",
                "test_case",
                "async_fn",
                "unsafe_fn",
                "const_fn",
                "extern_fn",
                "generic_where",
            },
        )
        self.assertIn("#![allow(dead_code)]", split.non_function_content)
        self.assertIn("pub use crate::prelude::*;", split.non_function_content)
        self.assertIn("Bar as RenamedBar", split.non_function_content)
        self.assertIn("use crate::glob::*;", split.non_function_content)
        self.assertIn("#[cfg(feature = \"std\")]", split.non_function_content)
        self.assertIn("Beta as RenamedBeta", split.non_function_content)
        self.assertIn("#[test]", split.function_content_dict["test_case"])
        self.assertIn("#[should_panic]", split.function_content_dict["test_case"])
        self.assertIn("#[allow(clippy::needless_return)]", split.function_content_dict["async_fn"])
        self.assertIn("where", split.function_content_dict["generic_where"])

    def test_ast_split_preserves_cfg_duplicate_function_variants(self):
        code = "\n".join(
            [
                "#[cfg(unix)]",
                "pub fn platform_value() -> i32 { 1 }",
                "#[cfg(windows)]",
                "pub fn platform_value() -> i32 { 2 }",
                "pub fn caller() -> i32 { platform_value() }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"platform_value", "caller"})
        self.assertEqual(split.output_content.count("pub fn platform_value"), 2)
        self.assertIn("#[cfg(unix)]", split.output_content)
        self.assertIn("#[cfg(windows)]", split.output_content)

    def test_ast_split_preserves_multiple_impl_blocks_for_same_type(self):
        code = "\n".join(
            [
                "pub struct Node { value: i32 }",
                "impl Node {",
                "    pub fn new(value: i32) -> Self { Self { value } }",
                "}",
                "impl Node {",
                "    pub fn value(&self) -> i32 { self.value }",
                "}",
                "pub struct Wrapper<T> { value: T }",
                "impl<T> Wrapper<T> {",
                "    pub fn new(value: T) -> Self { Self { value } }",
                "}",
                "impl<T> Wrapper<T>",
                "where",
                "    T: Clone,",
                "{",
                "    pub fn cloned(&self) -> T { self.value.clone() }",
                "}",
                "pub fn use_node(node: &Node) -> i32 { node.value() }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"use_node"})
        self.assertEqual(split.output_content.count("impl Node"), 2)
        self.assertIn("pub fn new(value: i32)", split.output_content)
        self.assertIn("pub fn value(&self)", split.output_content)
        self.assertEqual(split.output_content.count("impl<T> Wrapper<T>"), 2)
        self.assertIn("pub fn cloned(&self)", split.output_content)

    def test_ast_split_preserves_cfg_duplicate_non_function_items(self):
        code = "\n".join(
            [
                "#[cfg(unix)]",
                "pub struct Platform { unix: bool }",
                "#[cfg(windows)]",
                "pub struct Platform { windows: bool }",
                "#[cfg(feature = \"a\")]",
                "macro_rules! platform_macro { () => { 1 }; }",
                "#[cfg(feature = \"b\")]",
                "macro_rules! platform_macro { () => { 2 }; }",
                "pub fn use_platform() {}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"use_platform"})
        self.assertEqual(split.output_content.count("pub struct Platform"), 2)
        self.assertEqual(split.output_content.count("macro_rules! platform_macro"), 2)
        self.assertIn("#[cfg(unix)]", split.output_content)
        self.assertIn("#[cfg(windows)]", split.output_content)

    def test_ast_split_keeps_nested_module_as_extra(self):
        code = "\n".join(
            [
                "pub mod nested {",
                "    pub fn hidden() -> i32 { 1 }",
                "}",
                "pub fn visible() -> i32 { nested::hidden() }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"visible"})
        self.assertIn("pub mod nested", split.non_function_content)
        self.assertIn("pub fn hidden()", split.non_function_content)

    def test_ast_split_preserves_doc_comments_and_cfg_attr(self):
        code = "\n".join(
            [
                "//! module level docs",
                "#![cfg_attr(test, allow(unused_imports))]",
                "/// struct docs",
                "#[cfg_attr(feature = \"debug\", derive(Debug))]",
                "pub struct Documented {",
                "    pub value: i32,",
                "}",
                "/// function docs",
                "#[cfg_attr(feature = \"inline\", inline)]",
                "pub fn documented_fn() -> i32 {",
                "    1",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"documented_fn"})
        self.assertIn("//! module level docs", split.output_content)
        self.assertIn("#![cfg_attr(test, allow(unused_imports))]", split.output_content)
        self.assertIn("/// struct docs", split.non_function_content)
        self.assertIn("#[cfg_attr(feature = \"debug\", derive(Debug))]", split.non_function_content)
        self.assertIn("/// function docs", split.function_content_dict["documented_fn"])
        self.assertIn("#[cfg_attr(feature = \"inline\", inline)]", split.function_content_dict["documented_fn"])

    def test_ast_split_preserves_extern_block_as_extra(self):
        code = "\n".join(
            [
                "extern \"C\" {",
                "    pub fn malloc(size: usize) -> *mut u8;",
                "    pub static errno: i32;",
                "}",
                "pub fn wrapper() -> i32 { 0 }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"wrapper"})
        self.assertIn("extern \"C\"", split.output_content)
        self.assertIn("pub fn malloc", split.output_content)
        self.assertIn("pub static errno", split.output_content)

    def test_ast_split_preserves_macro_invocation_items(self):
        code = "\n".join(
            [
                "thread_local! {",
                "    pub static LOCAL_COUNT: std::cell::Cell<u32> = std::cell::Cell::new(0);",
                "}",
                "bitflags! {",
                "    pub struct Flags: u32 {",
                "        const A = 0b0001;",
                "    }",
                "}",
                "pub fn read_flags() -> u32 { 1 }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"read_flags"})
        self.assertIn("thread_local!", split.output_content)
        self.assertIn("LOCAL_COUNT", split.output_content)
        self.assertIn("bitflags!", split.output_content)
        self.assertIn("pub struct Flags", split.output_content)

    def test_ast_split_preserves_cfg_duplicate_const_static_type_and_macro_items(self):
        code = "\n".join(
            [
                "#[cfg(unix)]",
                "pub const BUFFER_SIZE: usize = 4096;",
                "#[cfg(windows)]",
                "pub const BUFFER_SIZE: usize = 8192;",
                "#[cfg(unix)]",
                "pub static PLATFORM_NAME: &str = \"unix\";",
                "#[cfg(windows)]",
                "pub static PLATFORM_NAME: &str = \"windows\";",
                "#[cfg(feature = \"a\")]",
                "pub type PlatformWord = u32;",
                "#[cfg(feature = \"b\")]",
                "pub type PlatformWord = u64;",
                "#[cfg(feature = \"a\")]",
                "macro_rules! choose_platform { () => { 1 }; }",
                "#[cfg(feature = \"b\")]",
                "macro_rules! choose_platform { () => { 2 }; }",
                "pub fn platform_word() -> usize { BUFFER_SIZE }",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"platform_word"})
        self.assertEqual(split.output_content.count("pub const BUFFER_SIZE"), 2)
        self.assertEqual(split.output_content.count("pub static PLATFORM_NAME"), 2)
        self.assertEqual(split.output_content.count("pub type PlatformWord"), 2)
        self.assertEqual(split.output_content.count("macro_rules! choose_platform"), 2)

    def test_ast_split_preserves_trait_impl_variants_and_impl_associated_items(self):
        code = "\n".join(
            [
                "pub trait Convert<T> {",
                "    type Error;",
                "    const NAME: &'static str;",
                "    fn convert(value: T) -> Result<Self, Self::Error>",
                "    where",
                "        Self: Sized;",
                "}",
                "pub struct Holder<T> { value: T }",
                "impl<T> Holder<T> {",
                "    pub const KIND: &'static str = \"holder\";",
                "    pub fn new(value: T) -> Self { Self { value } }",
                "}",
                "impl<T> Convert<T> for Holder<T>",
                "where",
                "    T: Clone,",
                "{",
                "    type Error = ();",
                "    const NAME: &'static str = \"holder\";",
                "    fn convert(value: T) -> Result<Self, Self::Error> { Ok(Self { value }) }",
                "}",
                "pub fn free_fn() {}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"free_fn"})
        self.assertIn("pub trait Convert", split.non_function_content)
        self.assertIn("pub const KIND", split.non_function_content)
        self.assertIn("impl<T> Convert<T> for Holder<T>", split.non_function_content)
        self.assertIn("fn convert(value: T)", split.non_function_content)

    def test_ast_split_keeps_cfg_test_module_functions_nested(self):
        code = "\n".join(
            [
                "pub fn exported() -> i32 { 1 }",
                "#[cfg(test)]",
                "mod tests {",
                "    #[test]",
                "    fn inner_test() {",
                "        assert_eq!(super::exported(), 1);",
                "    }",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"exported"})
        self.assertNotIn("inner_test", split.function_content_dict)
        self.assertIn("mod tests", split.non_function_content)
        self.assertIn("fn inner_test()", split.non_function_content)

    def test_ast_split_handles_raw_identifiers(self):
        code = "\n".join(
            [
                "pub struct r#match { pub r#type: i32 }",
                "pub fn r#type(value: r#match) -> i32 {",
                "    value.r#type",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"r#type"})
        self.assertIn("pub struct r#match", split.non_function_content)
        self.assertIn("value.r#type", split.function_content_dict["r#type"])

    def test_ast_split_handles_multiline_signature_const_generics_and_unsafe_extern(self):
        code = "\n".join(
            [
                "#[inline]",
                "pub fn borrow_array<'a, T, const N: usize>(",
                "    value: &'a [T; N],",
                ") -> &'a [T; N]",
                "where",
                "    T: Clone,",
                "{",
                "    value",
                "}",
                "#[no_mangle]",
                "pub unsafe extern \"C\" fn ffi_value(",
                "    value: i32,",
                ") -> i32 {",
                "    value",
                "}",
            ]
        )

        split = split_rust_code_structural(code)

        self.assertTrue(split.ast_ok, split.diagnostic)
        self.assertEqual(set(split.function_content_dict), {"borrow_array", "ffi_value"})
        self.assertIn("const N: usize", split.function_content_dict["borrow_array"])
        self.assertIn("where", split.function_content_dict["borrow_array"])
        self.assertIn("pub unsafe extern \"C\" fn ffi_value", split.function_content_dict["ffi_value"])


if __name__ == "__main__":
    unittest.main()
