use quote::ToTokens;
use serde_json::json;
use std::env;
use std::fs;
use syn::visit::{self, Visit};
use syn::{
    parse_file, spanned::Spanned, Attribute, Fields, ForeignItem, Generics, ImplItem, Item,
    ItemUse, TraitItem, UseTree,
};

fn tokens(value: &impl ToTokens) -> String {
    value.to_token_stream().to_string()
}

#[derive(Default)]
struct SafetyVisitor {
    violations: Vec<serde_json::Value>,
}

impl SafetyVisitor {
    fn record(&mut self, kind: &str, span: proc_macro2::Span, detail: String) {
        let start = span.start();
        let end = span.end();
        self.violations.push(json!({
            "kind": kind,
            "start_line": start.line,
            "end_line": end.line,
            "detail": detail,
        }));
    }

    fn record_foreign_abi(&mut self, signature: &syn::Signature) {
        let Some(abi) = signature.abi.as_ref() else {
            return;
        };
        let is_rust_abi = abi
            .name
            .as_ref()
            .map(|name| name.value() == "Rust")
            .unwrap_or(false);
        if !is_rust_abi {
            self.record("foreign_abi", abi.span(), tokens(abi));
        }
    }
}

impl<'ast> Visit<'ast> for SafetyVisitor {
    fn visit_expr_unsafe(&mut self, node: &'ast syn::ExprUnsafe) {
        self.record("unsafe_block", node.span(), "unsafe block".to_string());
        visit::visit_expr_unsafe(self, node);
    }

    fn visit_item_fn(&mut self, node: &'ast syn::ItemFn) {
        self.record_foreign_abi(&node.sig);
        if node.sig.unsafety.is_some() {
            self.record(
                "unsafe_function",
                node.sig.span(),
                node.sig.ident.to_string(),
            );
        }
        visit::visit_item_fn(self, node);
    }

    fn visit_impl_item_method(&mut self, node: &'ast syn::ImplItemMethod) {
        self.record_foreign_abi(&node.sig);
        if node.sig.unsafety.is_some() {
            self.record(
                "unsafe_function",
                node.sig.span(),
                node.sig.ident.to_string(),
            );
        }
        visit::visit_impl_item_method(self, node);
    }

    fn visit_trait_item_method(&mut self, node: &'ast syn::TraitItemMethod) {
        self.record_foreign_abi(&node.sig);
        if node.sig.unsafety.is_some() {
            self.record(
                "unsafe_function",
                node.sig.span(),
                node.sig.ident.to_string(),
            );
        }
        visit::visit_trait_item_method(self, node);
    }

    fn visit_item_foreign_mod(&mut self, node: &'ast syn::ItemForeignMod) {
        self.record("foreign_module", node.span(), tokens(&node.abi));
        visit::visit_item_foreign_mod(self, node);
    }

    fn visit_item_impl(&mut self, node: &'ast syn::ItemImpl) {
        if node.unsafety.is_some() {
            self.record("unsafe_impl", node.span(), tokens(&node.self_ty));
        }
        visit::visit_item_impl(self, node);
    }

    fn visit_item_static(&mut self, node: &'ast syn::ItemStatic) {
        if node.mutability.is_some() {
            self.record("mutable_static", node.span(), node.ident.to_string());
        }
        visit::visit_item_static(self, node);
    }

    fn visit_type_ptr(&mut self, node: &'ast syn::TypePtr) {
        self.record("raw_pointer", node.span(), tokens(node));
        visit::visit_type_ptr(self, node);
    }

    fn visit_type_bare_fn(&mut self, node: &'ast syn::TypeBareFn) {
        if let Some(abi) = node.abi.as_ref() {
            let is_rust_abi = abi
                .name
                .as_ref()
                .map(|name| name.value() == "Rust")
                .unwrap_or(false);
            if !is_rust_abi {
                self.record("foreign_abi", abi.span(), tokens(abi));
            }
        }
        visit::visit_type_bare_fn(self, node);
    }

    fn visit_macro(&mut self, node: &'ast syn::Macro) {
        if node.path.is_ident("todo") || node.path.is_ident("unimplemented") {
            self.record("placeholder_macro", node.span(), tokens(&node.path));
        }
        visit::visit_macro(self, node);
    }
}

fn canonical_attributes(attributes: &[Attribute]) -> String {
    attributes
        .iter()
        .filter(|attribute| !attribute.path.is_ident("doc"))
        .map(tokens)
        .collect::<Vec<_>>()
        .join("|")
}

fn item_attributes(item: &Item) -> Option<&[Attribute]> {
    match item {
        Item::Const(value) => Some(&value.attrs),
        Item::Enum(value) => Some(&value.attrs),
        Item::ExternCrate(value) => Some(&value.attrs),
        Item::Fn(value) => Some(&value.attrs),
        Item::ForeignMod(value) => Some(&value.attrs),
        Item::Impl(value) => Some(&value.attrs),
        Item::Macro(value) => Some(&value.attrs),
        Item::Macro2(value) => Some(&value.attrs),
        Item::Mod(value) => Some(&value.attrs),
        Item::Static(value) => Some(&value.attrs),
        Item::Struct(value) => Some(&value.attrs),
        Item::Trait(value) => Some(&value.attrs),
        Item::TraitAlias(value) => Some(&value.attrs),
        Item::Type(value) => Some(&value.attrs),
        Item::Union(value) => Some(&value.attrs),
        Item::Use(value) => Some(&value.attrs),
        Item::Verbatim(_) => None,
        #[allow(unreachable_patterns)]
        _ => None,
    }
}

fn canonical_cfg_attributes(item: &Item) -> String {
    let mut attributes = item_attributes(item)
        .unwrap_or_default()
        .iter()
        .filter(|attribute| attribute.path.is_ident("cfg"))
        .map(tokens)
        .collect::<Vec<_>>();
    attributes.sort();
    attributes.join("|")
}

fn canonical_generics(generics: &Generics) -> String {
    let params = generics
        .params
        .iter()
        .map(tokens)
        .collect::<Vec<_>>()
        .join(",");
    let predicates = generics
        .where_clause
        .as_ref()
        .map(|clause| {
            clause
                .predicates
                .iter()
                .map(tokens)
                .collect::<Vec<_>>()
                .join(",")
        })
        .unwrap_or_default();
    format!("params=[{}];where=[{}]", params, predicates)
}

fn canonical_fields(fields: &Fields) -> String {
    let (shape, values) = match fields {
        Fields::Named(named) => (
            "named",
            named
                .named
                .iter()
                .map(|field| {
                    format!(
                        "attrs=[{}];vis={};name={};type={}",
                        canonical_attributes(&field.attrs),
                        tokens(&field.vis),
                        field
                            .ident
                            .as_ref()
                            .map(ToString::to_string)
                            .unwrap_or_default(),
                        tokens(&field.ty),
                    )
                })
                .collect::<Vec<_>>(),
        ),
        Fields::Unnamed(unnamed) => (
            "unnamed",
            unnamed
                .unnamed
                .iter()
                .map(|field| {
                    format!(
                        "attrs=[{}];vis={};type={}",
                        canonical_attributes(&field.attrs),
                        tokens(&field.vis),
                        tokens(&field.ty),
                    )
                })
                .collect::<Vec<_>>(),
        ),
        Fields::Unit => ("unit", Vec::new()),
    };
    format!("{}:[{}]", shape, values.join(";"))
}

fn remove_doc_attributes(attributes: &mut Vec<Attribute>) {
    attributes.retain(|attribute| !attribute.path.is_ident("doc"));
}

fn strip_field_docs(fields: &mut Fields) {
    match fields {
        Fields::Named(named) => {
            for field in &mut named.named {
                remove_doc_attributes(&mut field.attrs);
            }
        }
        Fields::Unnamed(unnamed) => {
            for field in &mut unnamed.unnamed {
                remove_doc_attributes(&mut field.attrs);
            }
        }
        Fields::Unit => {}
    }
}

fn strip_item_docs(item: &mut Item) {
    match item {
        Item::Const(value) => remove_doc_attributes(&mut value.attrs),
        Item::Enum(value) => {
            remove_doc_attributes(&mut value.attrs);
            for variant in &mut value.variants {
                remove_doc_attributes(&mut variant.attrs);
                strip_field_docs(&mut variant.fields);
            }
        }
        Item::ExternCrate(value) => remove_doc_attributes(&mut value.attrs),
        Item::Fn(value) => remove_doc_attributes(&mut value.attrs),
        Item::ForeignMod(value) => {
            remove_doc_attributes(&mut value.attrs);
            for foreign_item in &mut value.items {
                match foreign_item {
                    ForeignItem::Fn(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Static(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Verbatim(_) => {}
                    #[allow(unreachable_patterns)]
                    _ => {}
                }
            }
        }
        Item::Impl(value) => {
            remove_doc_attributes(&mut value.attrs);
            for impl_item in &mut value.items {
                match impl_item {
                    ImplItem::Const(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Method(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Verbatim(_) => {}
                    #[allow(unreachable_patterns)]
                    _ => {}
                }
            }
        }
        Item::Macro(value) => remove_doc_attributes(&mut value.attrs),
        Item::Macro2(value) => remove_doc_attributes(&mut value.attrs),
        Item::Mod(value) => {
            remove_doc_attributes(&mut value.attrs);
            if let Some((_, items)) = &mut value.content {
                for child in items {
                    strip_item_docs(child);
                }
            }
        }
        Item::Static(value) => remove_doc_attributes(&mut value.attrs),
        Item::Struct(value) => {
            remove_doc_attributes(&mut value.attrs);
            strip_field_docs(&mut value.fields);
        }
        Item::Trait(value) => {
            remove_doc_attributes(&mut value.attrs);
            for trait_item in &mut value.items {
                match trait_item {
                    TraitItem::Const(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Method(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Verbatim(_) => {}
                    #[allow(unreachable_patterns)]
                    _ => {}
                }
            }
        }
        Item::TraitAlias(value) => remove_doc_attributes(&mut value.attrs),
        Item::Type(value) => remove_doc_attributes(&mut value.attrs),
        Item::Union(value) => {
            remove_doc_attributes(&mut value.attrs);
            for field in &mut value.fields.named {
                remove_doc_attributes(&mut field.attrs);
            }
        }
        Item::Use(value) => remove_doc_attributes(&mut value.attrs),
        Item::Verbatim(_) => {}
        #[allow(unreachable_patterns)]
        _ => {}
    }
}

fn canonical_item(item: &Item) -> String {
    let mut normalized = item.clone();
    strip_item_docs(&mut normalized);
    match &normalized {
        Item::Struct(value) => format!(
            "attrs=[{}];vis={};struct={};generics={};fields={}",
            canonical_attributes(&value.attrs),
            tokens(&value.vis),
            value.ident,
            canonical_generics(&value.generics),
            canonical_fields(&value.fields),
        ),
        Item::Enum(value) => {
            let variants = value
                .variants
                .iter()
                .map(|variant| {
                    let discriminant = variant
                        .discriminant
                        .as_ref()
                        .map(|(_, expression)| tokens(expression))
                        .unwrap_or_default();
                    format!(
                        "attrs=[{}];name={};fields={};discriminant={}",
                        canonical_attributes(&variant.attrs),
                        variant.ident,
                        canonical_fields(&variant.fields),
                        discriminant,
                    )
                })
                .collect::<Vec<_>>()
                .join(";");
            format!(
                "attrs=[{}];vis={};enum={};generics={};variants=[{}]",
                canonical_attributes(&value.attrs),
                tokens(&value.vis),
                value.ident,
                canonical_generics(&value.generics),
                variants,
            )
        }
        Item::Union(value) => {
            let fields = value
                .fields
                .named
                .iter()
                .map(|field| {
                    format!(
                        "attrs=[{}];vis={};name={};type={}",
                        canonical_attributes(&field.attrs),
                        tokens(&field.vis),
                        field
                            .ident
                            .as_ref()
                            .map(ToString::to_string)
                            .unwrap_or_default(),
                        tokens(&field.ty),
                    )
                })
                .collect::<Vec<_>>()
                .join(";");
            format!(
                "attrs=[{}];vis={};union={};generics={};fields=[{}]",
                canonical_attributes(&value.attrs),
                tokens(&value.vis),
                value.ident,
                canonical_generics(&value.generics),
                fields,
            )
        }
        Item::Type(value) => format!(
            "attrs=[{}];vis={};type={};generics={};target={}",
            canonical_attributes(&value.attrs),
            tokens(&value.vis),
            value.ident,
            canonical_generics(&value.generics),
            tokens(&value.ty),
        ),
        _ => tokens(item),
    }
}

fn item_kind_and_name(item: &Item) -> (&'static str, String) {
    match item {
        Item::Const(value) => ("Const", value.ident.to_string()),
        Item::Enum(value) => ("Enum", value.ident.to_string()),
        Item::ExternCrate(value) => ("ExternCrate", value.ident.to_string()),
        Item::Fn(value) => ("Function", value.sig.ident.to_string()),
        Item::ForeignMod(value) => ("ForeignMod", tokens(&value.abi)),
        Item::Impl(value) => {
            let self_ty = tokens(&value.self_ty);
            let name = value
                .trait_
                .as_ref()
                .map(|(_, path, _)| format!("{} for {}", tokens(path), self_ty))
                .unwrap_or(self_ty);
            ("Impl", name)
        }
        Item::Macro(value) => {
            let name = value
                .ident
                .as_ref()
                .map(ToString::to_string)
                .or_else(|| {
                    value
                        .mac
                        .path
                        .segments
                        .last()
                        .map(|segment| segment.ident.to_string())
                })
                .unwrap_or_else(|| tokens(&value.mac.path));
            ("Macro", name)
        }
        Item::Macro2(value) => ("Macro2", value.ident.to_string()),
        Item::Mod(value) => ("Mod", value.ident.to_string()),
        Item::Static(value) => ("Static", value.ident.to_string()),
        Item::Struct(value) => ("Struct", value.ident.to_string()),
        Item::Trait(value) => ("Trait", value.ident.to_string()),
        Item::TraitAlias(value) => ("TraitAlias", value.ident.to_string()),
        Item::Type(value) => ("Type", value.ident.to_string()),
        Item::Union(value) => ("Union", value.ident.to_string()),
        Item::Use(value) => ("Use", tokens(&value.tree)),
        Item::Verbatim(value) => ("Verbatim", tokens(value)),
        #[allow(unreachable_patterns)]
        _ => ("Unknown", tokens(item)),
    }
}

fn inventory_record(
    inventory: &mut Vec<serde_json::Value>,
    item_type: &str,
    name: String,
    scope: &str,
    span: proc_macro2::Span,
    canonical: String,
) {
    let start = span.start();
    let end = span.end();
    inventory.push(json!({
        "type": item_type,
        "name": name,
        "scope": scope,
        "start_line": start.line,
        "end_line": end.line,
        "canonical": canonical,
    }));
}

fn child_scope(scope: &str, child: &str) -> String {
    if scope.is_empty() {
        child.to_string()
    } else {
        format!("{}::{}", scope, child)
    }
}

fn use_binding_key(item: &ItemUse, imported_path: &str, local_name: &str) -> String {
    format!(
        "attrs=[{}];vis={};path={};binding={}",
        canonical_attributes(&item.attrs),
        tokens(&item.vis),
        imported_path,
        local_name,
    )
}

fn collect_use_tree_inventory(
    item: &ItemUse,
    tree: &UseTree,
    prefix: &[String],
    scope: &str,
    inventory: &mut Vec<serde_json::Value>,
) {
    match tree {
        UseTree::Path(path) => {
            let mut nested_prefix = prefix.to_vec();
            nested_prefix.push(path.ident.to_string());
            collect_use_tree_inventory(item, &path.tree, &nested_prefix, scope, inventory);
        }
        UseTree::Name(name) => {
            let ident = name.ident.to_string();
            let (imported_path, local_name) = if ident == "self" && !prefix.is_empty() {
                (
                    prefix.join("::"),
                    prefix.last().cloned().unwrap_or_default(),
                )
            } else {
                let mut full_path = prefix.to_vec();
                full_path.push(ident.clone());
                (full_path.join("::"), ident)
            };
            let key = use_binding_key(item, &imported_path, &local_name);
            inventory_record(
                inventory,
                "UseBinding",
                key.clone(),
                scope,
                name.span(),
                key,
            );
        }
        UseTree::Rename(rename) => {
            let mut full_path = prefix.to_vec();
            full_path.push(rename.ident.to_string());
            let key = use_binding_key(item, &full_path.join("::"), &rename.rename.to_string());
            inventory_record(
                inventory,
                "UseBinding",
                key.clone(),
                scope,
                rename.span(),
                key,
            );
        }
        UseTree::Glob(glob) => {
            let mut full_path = prefix.to_vec();
            full_path.push("*".to_string());
            let key = use_binding_key(item, &full_path.join("::"), "*");
            inventory_record(
                inventory,
                "UseBinding",
                key.clone(),
                scope,
                glob.span(),
                key,
            );
        }
        UseTree::Group(group) => {
            for child in &group.items {
                collect_use_tree_inventory(item, child, prefix, scope, inventory);
            }
        }
    }
}

fn collect_item_inventory(item: &Item, scope: &str, inventory: &mut Vec<serde_json::Value>) {
    let (item_type, name) = item_kind_and_name(item);
    inventory_record(
        inventory,
        item_type,
        name.clone(),
        scope,
        item.span(),
        canonical_item(item),
    );

    match item {
        Item::Use(value) => {
            let prefix = if value.leading_colon.is_some() {
                vec![String::new()]
            } else {
                Vec::new()
            };
            collect_use_tree_inventory(value, &value.tree, &prefix, scope, inventory);
        }
        Item::Mod(value) => {
            if let Some((_, items)) = &value.content {
                let nested_scope = child_scope(scope, &value.ident.to_string());
                for child in items {
                    collect_item_inventory(child, &nested_scope, inventory);
                }
            }
        }
        Item::Impl(value) => {
            let impl_scope = child_scope(scope, &name);
            for associated in &value.items {
                let (kind, associated_name) = match associated {
                    ImplItem::Const(item) => ("ImplConst", item.ident.to_string()),
                    ImplItem::Method(item) => ("ImplMethod", item.sig.ident.to_string()),
                    ImplItem::Type(item) => ("ImplType", item.ident.to_string()),
                    ImplItem::Macro(item) => ("ImplMacro", tokens(&item.mac.path)),
                    ImplItem::Verbatim(item) => ("ImplVerbatim", tokens(item)),
                    #[allow(unreachable_patterns)]
                    _ => ("ImplUnknown", tokens(associated)),
                };
                let mut normalized = associated.clone();
                match &mut normalized {
                    ImplItem::Const(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Method(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    ImplItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    _ => {}
                }
                inventory_record(
                    inventory,
                    kind,
                    associated_name,
                    &impl_scope,
                    associated.span(),
                    tokens(&normalized),
                );
            }
        }
        Item::Trait(value) => {
            let trait_scope = child_scope(scope, &value.ident.to_string());
            for associated in &value.items {
                let (kind, associated_name) = match associated {
                    TraitItem::Const(item) => ("TraitConst", item.ident.to_string()),
                    TraitItem::Method(item) => ("TraitMethod", item.sig.ident.to_string()),
                    TraitItem::Type(item) => ("TraitType", item.ident.to_string()),
                    TraitItem::Macro(item) => ("TraitMacro", tokens(&item.mac.path)),
                    TraitItem::Verbatim(item) => ("TraitVerbatim", tokens(item)),
                    #[allow(unreachable_patterns)]
                    _ => ("TraitUnknown", tokens(associated)),
                };
                let mut normalized = associated.clone();
                match &mut normalized {
                    TraitItem::Const(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Method(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    TraitItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    _ => {}
                }
                inventory_record(
                    inventory,
                    kind,
                    associated_name,
                    &trait_scope,
                    associated.span(),
                    tokens(&normalized),
                );
            }
        }
        Item::ForeignMod(value) => {
            let foreign_scope = child_scope(scope, &tokens(&value.abi));
            for foreign in &value.items {
                let (kind, foreign_name) = match foreign {
                    ForeignItem::Fn(item) => ("ForeignFunction", item.sig.ident.to_string()),
                    ForeignItem::Static(item) => ("ForeignStatic", item.ident.to_string()),
                    ForeignItem::Type(item) => ("ForeignType", item.ident.to_string()),
                    ForeignItem::Macro(item) => ("ForeignMacro", tokens(&item.mac.path)),
                    ForeignItem::Verbatim(item) => ("ForeignVerbatim", tokens(item)),
                    #[allow(unreachable_patterns)]
                    _ => ("ForeignUnknown", tokens(foreign)),
                };
                let mut normalized = foreign.clone();
                match &mut normalized {
                    ForeignItem::Fn(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Static(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Type(item) => remove_doc_attributes(&mut item.attrs),
                    ForeignItem::Macro(item) => remove_doc_attributes(&mut item.attrs),
                    _ => {}
                }
                inventory_record(
                    inventory,
                    kind,
                    foreign_name,
                    &foreign_scope,
                    foreign.span(),
                    tokens(&normalized),
                );
            }
        }
        _ => {}
    }
}

fn push_definition(
    definitions: &mut Vec<serde_json::Value>,
    item_type: &str,
    name: String,
    span: proc_macro2::Span,
    canonical: String,
) {
    let start = span.start();
    let end = span.end();
    definitions.push(json!({
        "type": item_type,
        "name": name,
        "start_line": start.line,
        "end_line": end.line,
        "canonical": canonical,
    }));
}

fn extract_definitions(file_path: &str) -> Result<serde_json::Value, Box<dyn std::error::Error>> {
    let content = fs::read_to_string(file_path)?;
    let file = parse_file(&content)?;

    let mut safety_visitor = SafetyVisitor::default();
    safety_visitor.visit_file(&file);

    let mut definitions = vec![];
    let mut inventory = vec![];

    for item in file.items {
        let canonical = canonical_item(&item);
        let cfg_key = canonical_cfg_attributes(&item);
        collect_item_inventory(&item, "", &mut inventory);
        let definition_count = definitions.len();
        match item {
            Item::Fn(func_item) => {
                let ident = &func_item.sig.ident;
                push_definition(
                    &mut definitions,
                    "Function",
                    ident.to_string(),
                    func_item.span(),
                    canonical,
                );
            }
            Item::Struct(item_struct) => {
                push_definition(
                    &mut definitions,
                    "Struct",
                    item_struct.ident.to_string(),
                    item_struct.span(),
                    canonical,
                );
            }
            Item::Enum(item_enum) => {
                push_definition(
                    &mut definitions,
                    "Enum",
                    item_enum.ident.to_string(),
                    item_enum.span(),
                    canonical,
                );
            }
            Item::Trait(item_trait) => {
                push_definition(
                    &mut definitions,
                    "Trait",
                    item_trait.ident.to_string(),
                    item_trait.span(),
                    canonical,
                );
            }
            Item::Union(item_union) => {
                push_definition(
                    &mut definitions,
                    "Union",
                    item_union.ident.to_string(),
                    item_union.span(),
                    canonical,
                );
            }
            Item::Type(item_type) => {
                push_definition(
                    &mut definitions,
                    "Type",
                    item_type.ident.to_string(),
                    item_type.span(),
                    canonical,
                );
            }
            Item::Const(item_const) => {
                push_definition(
                    &mut definitions,
                    "Const",
                    item_const.ident.to_string(),
                    item_const.span(),
                    canonical,
                );
            }
            Item::Static(item_static) => {
                push_definition(
                    &mut definitions,
                    "Static",
                    item_static.ident.to_string(),
                    item_static.span(),
                    canonical,
                );
            }
            Item::Use(item_use) => {
                push_definition(
                    &mut definitions,
                    "Use",
                    item_use.to_token_stream().to_string(),
                    item_use.span(),
                    canonical,
                );
            }
            Item::ExternCrate(item_extern_crate) => {
                push_definition(
                    &mut definitions,
                    "ExternCrate",
                    item_extern_crate.ident.to_string(),
                    item_extern_crate.span(),
                    canonical,
                );
            }
            Item::Mod(item_mod) => {
                push_definition(
                    &mut definitions,
                    "Mod",
                    item_mod.ident.to_string(),
                    item_mod.span(),
                    canonical,
                );
            }
            Item::Macro(item_macro) => {
                let name = item_macro
                    .mac
                    .path
                    .segments
                    .last()
                    .map(|segment| segment.ident.to_string())
                    .unwrap_or_else(|| item_macro.mac.path.to_token_stream().to_string());
                push_definition(
                    &mut definitions,
                    "Macro",
                    name,
                    item_macro.span(),
                    canonical,
                );
            }
            Item::Impl(item_impl) => {
                let self_ty = item_impl.self_ty.to_token_stream().to_string();
                let name = if let Some((_, path, _)) = &item_impl.trait_ {
                    format!("{} for {}", path.to_token_stream(), self_ty)
                } else {
                    self_ty
                };
                push_definition(&mut definitions, "Impl", name, item_impl.span(), canonical);
            }
            Item::ForeignMod(item_foreign) => push_definition(
                &mut definitions,
                "ForeignMod",
                tokens(&item_foreign.abi),
                item_foreign.span(),
                canonical,
            ),
            Item::Macro2(item_macro) => push_definition(
                &mut definitions,
                "Macro2",
                item_macro.ident.to_string(),
                item_macro.span(),
                canonical,
            ),
            Item::TraitAlias(item_alias) => push_definition(
                &mut definitions,
                "TraitAlias",
                item_alias.ident.to_string(),
                item_alias.span(),
                canonical,
            ),
            Item::Verbatim(tokens) => push_definition(
                &mut definitions,
                "Verbatim",
                tokens.to_string(),
                tokens.span(),
                canonical,
            ),
            #[allow(unreachable_patterns)]
            _ => {}
        }
        if definitions.len() > definition_count {
            if let Some(definition) = definitions.last_mut() {
                definition["cfg_key"] = json!(cfg_key);
            }
        }
    }

    Ok(json!({
        "schema_version": 3,
        "items": definitions,
        "inventory": inventory,
        "safety": safety_visitor.violations,
    }))
}

fn main() {
    // 获取命令行参数
    let args: Vec<String> = env::args().collect();
    if args.len() != 3 {
        eprintln!("Usage: {} <path_to_rust_file> <output_json_file>", args[0]);
        std::process::exit(1);
    }
    let rs_file_path = &args[1];
    let output_file_path = &args[2];

    match extract_definitions(rs_file_path) {
        Ok(definitions) => {
            let json_str =
                serde_json::to_string_pretty(&definitions).expect("Unable to serialize to JSON");
            fs::write(output_file_path, json_str).expect("Unable to write file");
        }
        Err(e) => {
            eprintln!("Error: {}", e);
        }
    }
}
