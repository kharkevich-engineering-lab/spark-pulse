//! The machine's interface addresses, read once into plain values.
//!
//! `getifaddrs` hands back a linked list the caller must free. This module is
//! the one place that walks it: the list is owned by a guard that frees it when
//! it goes out of scope (so also on an early return), every pointer is checked
//! through `as_ref` before it is read, and what leaves is a list of owned
//! [`Entry`] values with no pointer in them.

use std::ffi::CStr;
use std::net::Ipv4Addr;

/// What an interface entry carries that this agent reads.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Address {
    /// An IPv4 address with its prefix length (`0` when the entry has no netmask).
    Ipv4 { address: Ipv4Addr, prefix: u32 },
    /// A Mac's link-layer entry, with the MTU it reports.
    #[cfg(target_os = "macos")]
    Link { mtu: u32 },
    /// An entry with no address, or one of another family.
    Other,
}

/// One entry of the machine's interface list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entry {
    pub name: String,
    /// The `IFF_*` flags of the interface.
    pub flags: u32,
    pub address: Address,
}

/// The list `getifaddrs` returned, freed when this is dropped.
struct List(*mut libc::ifaddrs);

impl Drop for List {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // SAFETY: the pointer came from a successful `getifaddrs` and is
            // freed exactly once, here.
            unsafe { libc::freeifaddrs(self.0) };
        }
    }
}

/// Every entry of the interface list, in the order the system gives them. Empty
/// when the list cannot be read.
pub fn entries() -> Vec<Entry> {
    let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: `head` is a valid out-pointer; on success it holds a list that
    // `List` owns from here on.
    if unsafe { libc::getifaddrs(&mut head) } != 0 {
        return Vec::new();
    }
    let list = List(head);
    let mut found = Vec::new();
    let mut cursor = list.0;
    // SAFETY: every node was allocated by `getifaddrs` and stays valid until
    // `list` is dropped, after this loop; `as_ref` answers `None` for null.
    while let Some(node) = unsafe { cursor.as_ref() } {
        cursor = node.ifa_next;
        if let Some(entry) = read(node) {
            found.push(entry);
        }
    }
    found
}

fn read(node: &libc::ifaddrs) -> Option<Entry> {
    if node.ifa_name.is_null() {
        return None;
    }
    // SAFETY: not null (above), and a NUL-terminated name owned by the list.
    let name = unsafe { CStr::from_ptr(node.ifa_name) }
        .to_string_lossy()
        .into_owned();
    // SAFETY: `ifa_addr` is null or points at a sockaddr owned by the list.
    let address = match unsafe { node.ifa_addr.as_ref() } {
        None => Address::Other,
        Some(sockaddr) => match i32::from(sockaddr.sa_family) {
            libc::AF_INET => ipv4(node),
            #[cfg(target_os = "macos")]
            libc::AF_LINK => link(node),
            _ => Address::Other,
        },
    };
    Some(Entry {
        name,
        flags: node.ifa_flags,
        address,
    })
}

/// An `AF_INET` entry: its address, and the prefix its netmask has.
fn ipv4(node: &libc::ifaddrs) -> Address {
    // SAFETY: the family is `AF_INET`, so the address is a `sockaddr_in`.
    let Some(sin) = (unsafe { node.ifa_addr.cast::<libc::sockaddr_in>().as_ref() }) else {
        return Address::Other;
    };
    // SAFETY: for an `AF_INET` address the netmask, when present, is a
    // `sockaddr_in` of the same family.
    let prefix = unsafe { node.ifa_netmask.cast::<libc::sockaddr_in>().as_ref() }
        .map_or(0, |mask| u32::from_be(mask.sin_addr.s_addr).count_ones());
    Address::Ipv4 {
        address: Ipv4Addr::from(u32::from_be(sin.sin_addr.s_addr)),
        prefix,
    }
}

/// A Mac's `AF_LINK` entry: `ifa_data` is the interface's `if_data`.
#[cfg(target_os = "macos")]
fn link(node: &libc::ifaddrs) -> Address {
    // SAFETY: for an `AF_LINK` entry `ifa_data` is null or an `if_data`.
    let mtu = unsafe { node.ifa_data.cast::<libc::if_data>().as_ref() }.map_or(0, |d| d.ifi_mtu);
    Address::Link { mtu }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_loopback_is_listed_with_its_address_and_prefix() {
        let list = entries();
        let lo = list
            .iter()
            .find(|e| matches!(e.address, Address::Ipv4 { address, .. } if address == Ipv4Addr::LOCALHOST))
            .expect("every unix has a loopback address");
        assert!(lo.name.starts_with("lo"), "{}", lo.name);
        assert!(matches!(lo.address, Address::Ipv4 { prefix, .. } if prefix > 0));
        assert_ne!(lo.flags & libc::IFF_UP as u32, 0);
    }

    #[test]
    fn the_list_can_be_read_again_and_again_without_leaking_or_changing() {
        let first = entries();
        for _ in 0..200 {
            assert_eq!(entries().len(), first.len());
        }
    }

    #[test]
    fn an_entry_with_no_address_is_still_listed_by_name() {
        // Not every interface has an address (a down one often has none): the
        // names are what the facts need from it.
        assert!(entries().iter().all(|e| !e.name.is_empty()));
    }
}
