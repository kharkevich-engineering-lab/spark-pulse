//! Member offsets from the running kernel's BTF (`/sys/kernel/btf/vmlinux`).
//!
//! Aya cannot emit CO-RE field relocations for a Rust program, so the offsets
//! the victim walk needs (`task->cgroups->dfl_cgrp->kn->id`) are read here, once,
//! at attach time, and handed to the program as globals. This is a minimal
//! reader: the header, the type section and the string section, looking up
//! named struct members. It follows the format in `Documentation/bpf/btf.rst`.

use std::collections::HashMap;

const MAGIC: u16 = 0xEB9F;
const KIND_STRUCT: u32 = 4;

/// The struct members the victim walk needs, in bytes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct VictimOffsets {
    pub task_pid: u32,
    pub task_tgid: u32,
    pub task_cgroups: u32,
    pub css_set_dfl_cgrp: u32,
    pub cgroup_kn: u32,
    pub kn_id: u32,
}

/// What the walk needs, as `(struct, member)` pairs.
const WANTED: [(&str, &str); 6] = [
    ("task_struct", "pid"),
    ("task_struct", "tgid"),
    ("task_struct", "cgroups"),
    ("css_set", "dfl_cgrp"),
    ("cgroup", "kn"),
    ("kernfs_node", "id"),
];

fn u16_at(b: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_le_bytes(b.get(at..at + 2)?.try_into().ok()?))
}

fn u32_at(b: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_le_bytes(b.get(at..at + 4)?.try_into().ok()?))
}

fn name_at(strings: &[u8], off: u32) -> Option<&str> {
    let rest = strings.get(off as usize..)?;
    let end = rest.iter().position(|b| *b == 0)?;
    std::str::from_utf8(&rest[..end]).ok()
}

/// The trailing bytes after a type's 12-byte header, by kind.
fn extra_len(kind: u32, vlen: usize) -> Option<usize> {
    Some(match kind {
        1 => 4,             // INT
        2 | 7..=12 => 0,    // PTR, FWD, TYPEDEF, VOLATILE, CONST, RESTRICT, FUNC
        3 => 12,            // ARRAY
        4 | 5 => vlen * 12, // STRUCT, UNION
        6 => vlen * 8,      // ENUM
        13 => vlen * 8,     // FUNC_PROTO (13), see below
        14 => 4,            // VAR
        15 => vlen * 12,    // DATASEC
        16 => 0,            // FLOAT
        17 => 4,            // DECL_TAG
        18 => 0,            // TYPE_TAG
        19 => vlen * 12,    // ENUM64
        _ => return None,
    })
}

/// Member offsets (bytes) of the named members of the named structs.
pub fn member_offsets(
    btf: &[u8],
    wanted: &[(&str, &str)],
) -> Result<HashMap<(String, String), u32>, String> {
    if u16_at(btf, 0) != Some(MAGIC) {
        return Err("not a little-endian BTF blob".to_string());
    }
    let hdr_len = u32_at(btf, 4).ok_or("short BTF header")? as usize;
    let type_off = u32_at(btf, 8).ok_or("short BTF header")? as usize;
    let type_len = u32_at(btf, 12).ok_or("short BTF header")? as usize;
    let str_off = u32_at(btf, 16).ok_or("short BTF header")? as usize;
    let str_len = u32_at(btf, 20).ok_or("short BTF header")? as usize;
    let types = btf
        .get(hdr_len + type_off..hdr_len + type_off + type_len)
        .ok_or("the BTF type section is out of range")?;
    let strings = btf
        .get(hdr_len + str_off..hdr_len + str_off + str_len)
        .ok_or("the BTF string section is out of range")?;
    let mut found = HashMap::new();
    let mut at = 0;
    while at + 12 <= types.len() {
        let name_off = u32_at(types, at).ok_or("short type")?;
        let info = u32_at(types, at + 4).ok_or("short type")?;
        let kind = (info >> 24) & 0x1f;
        let kflag = info >> 31 == 1;
        let vlen = (info & 0xffff) as usize;
        let extra = extra_len(kind, vlen).ok_or_else(|| format!("unknown BTF kind {kind}"))?;
        if kind == KIND_STRUCT {
            if let Some(name) = name_at(strings, name_off) {
                for (s, m) in wanted.iter().filter(|(s, _)| *s == name) {
                    for i in 0..vlen {
                        let member = at + 12 + i * 12;
                        let mname = u32_at(types, member).ok_or("short member")?;
                        let offset = u32_at(types, member + 8).ok_or("short member")?;
                        // With the kind flag the low 24 bits are the bit offset
                        // of a bitfield and the rest its size.
                        let bits = if kflag { offset & 0x00ff_ffff } else { offset };
                        if name_at(strings, mname) == Some(m) && bits % 8 == 0 {
                            found
                                .entry((s.to_string(), m.to_string()))
                                .or_insert(bits / 8);
                        }
                    }
                }
            }
        }
        at += 12 + extra;
    }
    Ok(found)
}

/// The offsets the victim walk needs, or what is missing.
pub fn victim_offsets(btf: &[u8]) -> Result<VictimOffsets, String> {
    let found = member_offsets(btf, &WANTED)?;
    let get = |s: &str, m: &str| {
        found
            .get(&(s.to_string(), m.to_string()))
            .copied()
            .ok_or_else(|| format!("{s}.{m} is not in this kernel's BTF"))
    };
    Ok(VictimOffsets {
        task_pid: get("task_struct", "pid")?,
        task_tgid: get("task_struct", "tgid")?,
        task_cgroups: get("task_struct", "cgroups")?,
        css_set_dfl_cgrp: get("css_set", "dfl_cgrp")?,
        cgroup_kn: get("cgroup", "kn")?,
        kn_id: get("kernfs_node", "id")?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A tiny BTF blob: strings, then one `struct <name> { members }` per call.
    pub(crate) struct Blob {
        strings: Vec<u8>,
        types: Vec<u8>,
    }

    impl Blob {
        pub(crate) fn new() -> Blob {
            Blob {
                strings: vec![0],
                types: Vec::new(),
            }
        }

        fn string(&mut self, s: &str) -> u32 {
            let at = self.strings.len() as u32;
            self.strings.extend_from_slice(s.as_bytes());
            self.strings.push(0);
            at
        }

        /// An INT type, then a struct: members are `(name, byte offset)`.
        pub(crate) fn structure(&mut self, name: &str, members: &[(&str, u32)]) -> &mut Blob {
            let n = self.string(name);
            // An INT (4 extra bytes) the struct could name, to exercise the skip.
            self.types.extend_from_slice(&0u32.to_le_bytes());
            self.types.extend_from_slice(&(1u32 << 24).to_le_bytes());
            self.types.extend_from_slice(&4u32.to_le_bytes());
            self.types.extend_from_slice(&32u32.to_le_bytes());
            self.types.extend_from_slice(&n.to_le_bytes());
            self.types
                .extend_from_slice(&((KIND_STRUCT << 24) | members.len() as u32).to_le_bytes());
            self.types.extend_from_slice(&64u32.to_le_bytes());
            for (m, off) in members {
                let mn = self.string(m);
                self.types.extend_from_slice(&mn.to_le_bytes());
                self.types.extend_from_slice(&1u32.to_le_bytes());
                self.types.extend_from_slice(&(off * 8).to_le_bytes());
            }
            self
        }

        pub(crate) fn bytes(&self) -> Vec<u8> {
            let mut out = Vec::new();
            out.extend_from_slice(&MAGIC.to_le_bytes());
            out.extend_from_slice(&[1, 0]);
            out.extend_from_slice(&24u32.to_le_bytes());
            out.extend_from_slice(&0u32.to_le_bytes());
            out.extend_from_slice(&(self.types.len() as u32).to_le_bytes());
            out.extend_from_slice(&(self.types.len() as u32).to_le_bytes());
            out.extend_from_slice(&(self.strings.len() as u32).to_le_bytes());
            out.extend_from_slice(&self.types);
            out.extend_from_slice(&self.strings);
            out
        }
    }

    fn kernel() -> Vec<u8> {
        let mut b = Blob::new();
        b.structure("other", &[("pid", 1)])
            .structure(
                "task_struct",
                &[
                    ("flags", 0),
                    ("pid", 2360),
                    ("tgid", 2364),
                    ("cgroups", 3000),
                ],
            )
            .structure("css_set", &[("dfl_cgrp", 48)])
            .structure("cgroup", &[("self", 0), ("kn", 304)])
            .structure("kernfs_node", &[("count", 0), ("id", 96)]);
        b.bytes()
    }

    #[test]
    fn the_five_offsets_are_read_from_named_members() {
        let o = victim_offsets(&kernel()).unwrap();
        assert_eq!(
            o,
            VictimOffsets {
                task_pid: 2360,
                task_tgid: 2364,
                task_cgroups: 3000,
                css_set_dfl_cgrp: 48,
                cgroup_kn: 304,
                kn_id: 96,
            }
        );
    }

    #[test]
    fn a_member_the_kernel_lacks_is_named() {
        let mut b = Blob::new();
        b.structure("task_struct", &[("pid", 8), ("tgid", 12), ("cgroups", 16)]);
        let err = victim_offsets(&b.bytes()).unwrap_err();
        assert!(err.contains("css_set.dfl_cgrp"), "{err}");
    }

    #[test]
    fn something_that_is_not_btf_is_refused_not_panicked_on() {
        assert!(victim_offsets(b"nope").is_err());
        let mut cut = kernel();
        cut.truncate(40);
        assert!(victim_offsets(&cut).is_err());
    }
}
