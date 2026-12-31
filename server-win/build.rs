//! Embed packaging/windows/wiredesk.ico into wiredesk-server.exe with no extra crates.

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

fn parse_version_key(name: &str) -> Vec<u32> {
    name.split('.')
        .filter_map(|part| part.parse::<u32>().ok())
        .collect()
}

fn find_in_path(exe: &str) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        let candidate = dir.join(exe);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

fn find_msvc_rc() -> Option<PathBuf> {
    if let Some(rc_env) = env::var_os("RC") {
        let p = PathBuf::from(rc_env);
        if p.is_file() {
            return Some(p);
        }
    }
    if let Some(p) = find_in_path("rc.exe") {
        return Some(p);
    }
    let arch = if env::var("CARGO_CFG_TARGET_ARCH").as_deref() == Ok("aarch64") {
        "arm64"
    } else {
        "x64"
    };
    let kits_root = Path::new(r"C:\Program Files (x86)\Windows Kits\10\bin");
    let entries = fs::read_dir(kits_root).ok()?;
    let mut best: Option<(Vec<u32>, PathBuf)> = None;
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        let key = parse_version_key(&name);
        if key.is_empty() {
            continue;
        }
        let candidate = entry.path().join(arch).join("rc.exe");
        if candidate.is_file() {
            let replace = match &best {
                None => true,
                Some((best_key, _)) => key > *best_key,
            };
            if replace {
                best = Some((key, candidate));
            }
        }
    }
    best.map(|(_, path)| path)
}

fn find_gnu_windres() -> Option<PathBuf> {
    find_in_path("x86_64-w64-mingw32-windres").or_else(|| find_in_path("windres"))
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=../packaging/windows/wiredesk.ico");

    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") {
        return;
    }

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    let ico_path = manifest_dir
        .join("..")
        .join("packaging")
        .join("windows")
        .join("wiredesk.ico");
    if !ico_path.is_file() {
        panic!(
            "Windows icon file missing at {} — run `python3 scripts/render_icons.py`",
            ico_path.display()
        );
    }

    let ico_canonical = fs::canonicalize(&ico_path).unwrap_or(ico_path);
    let raw_path = ico_canonical.to_string_lossy();
    let ico_rc_path = if let Some(rest) = raw_path.strip_prefix(r"\\?\UNC\") {
        format!("//{}", rest.replace('\\', "/"))
    } else if let Some(rest) = raw_path.strip_prefix(r"\\?\") {
        rest.replace('\\', "/")
    } else {
        raw_path.replace('\\', "/")
    };

    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR"));
    let rc_path = out_dir.join("wiredesk.rc");
    fs::write(&rc_path, format!("1 ICON \"{ico_rc_path}\"\n"))
        .expect("Failed to write wiredesk.rc");

    match env::var("CARGO_CFG_TARGET_ENV").as_deref() {
        Ok("msvc") => {
            let rc = find_msvc_rc().unwrap_or_else(|| {
                panic!("rc.exe not found; cannot embed wiredesk.ico into MSVC binary")
            });
            let res_path = out_dir.join("wiredesk.res");
            let status = Command::new(&rc)
                .arg("/nologo")
                .arg("/fo")
                .arg(&res_path)
                .arg(&rc_path)
                .status()
                .unwrap_or_else(|e| panic!("Failed to run {}: {e}", rc.display()));
            if !status.success() {
                panic!("{} exited with status {status}", rc.display());
            }
            println!("cargo:rustc-link-arg-bins={}", res_path.display());
        }
        Ok("gnu") => {
            let Some(windres) = find_gnu_windres() else {
                println!(
                    "cargo:warning=windres not found; skipping Windows icon resource embedding"
                );
                return;
            };
            let obj_path = out_dir.join("wiredesk_res.o");
            let status = Command::new(&windres)
                .args(["-O", "coff"])
                .arg(&rc_path)
                .arg(&obj_path)
                .status()
                .unwrap_or_else(|e| panic!("Failed to run {}: {e}", windres.display()));
            if !status.success() {
                panic!("{} exited with status {status}", windres.display());
            }
            println!("cargo:rustc-link-arg-bins={}", obj_path.display());
        }
        _ => {}
    }
}
