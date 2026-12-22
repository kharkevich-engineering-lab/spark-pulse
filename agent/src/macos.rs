//! What a Mac says about itself, read from the kernel and the IO registry (#517).
//!
//! Facts are collected on the heartbeat, so nothing here starts a process:
//! `sw_vers`, `system_profiler` and `ioreg` print what `sysctl` and IOKit
//! answer directly. Anything that cannot be read is empty or `None`, never a
//! guess and never an error.

use std::collections::BTreeMap;
use std::ffi::{c_char, c_int, c_void, CStr, CString};

type CFTypeRef = *const c_void;
type IoObject = u32;

const UTF8: u32 = 0x0800_0100;
const SINT64: isize = 4;

#[link(name = "CoreFoundation", kind = "framework")]
extern "C" {
    fn CFRelease(object: CFTypeRef);
    fn CFGetTypeID(object: CFTypeRef) -> usize;
    fn CFStringGetTypeID() -> usize;
    fn CFNumberGetTypeID() -> usize;
    fn CFDataGetTypeID() -> usize;
    fn CFStringCreateWithCString(alloc: CFTypeRef, text: *const c_char, enc: u32) -> CFTypeRef;
    fn CFStringGetCString(s: CFTypeRef, buf: *mut c_char, size: isize, enc: u32) -> u8;
    fn CFNumberGetValue(n: CFTypeRef, kind: isize, out: *mut c_void) -> u8;
    fn CFDataGetLength(d: CFTypeRef) -> isize;
    fn CFDataGetBytePtr(d: CFTypeRef) -> *const u8;
}

#[link(name = "IOKit", kind = "framework")]
extern "C" {
    fn IOServiceMatching(name: *const c_char) -> CFTypeRef;
    fn IOServiceGetMatchingService(port: u32, matching: CFTypeRef) -> IoObject;
    fn IORegistryEntryCreateCFProperty(
        entry: IoObject,
        key: CFTypeRef,
        alloc: CFTypeRef,
        options: u32,
    ) -> CFTypeRef;
    fn IOObjectRelease(object: IoObject) -> c_int;
}

/// A Core Foundation object this code owns, released when it goes.
struct Owned(CFTypeRef);

impl Owned {
    fn new(object: CFTypeRef) -> Option<Self> {
        // Lazily: an `Owned` made of null and dropped is `CFRelease(NULL)`, which
        // ends the process.
        (!object.is_null()).then(|| Self(object))
    }

    fn string(text: &str) -> Option<Self> {
        let text = CString::new(text).ok()?;
        // SAFETY: a NUL-terminated string that outlives the call, which copies it.
        Self::new(unsafe { CFStringCreateWithCString(std::ptr::null(), text.as_ptr(), UTF8) })
    }

    fn text(&self) -> Option<String> {
        // SAFETY: the type is checked before the object is read as that type,
        // and the buffer's length is the one given.
        unsafe {
            if CFGetTypeID(self.0) == CFStringGetTypeID() {
                let mut buffer = [0 as c_char; 256];
                if CFStringGetCString(self.0, buffer.as_mut_ptr(), buffer.len() as isize, UTF8) == 0
                {
                    return None;
                }
                return Some(
                    CStr::from_ptr(buffer.as_ptr())
                        .to_string_lossy()
                        .into_owned(),
                );
            }
            // The device tree publishes some of its strings as bytes.
            if CFGetTypeID(self.0) == CFDataGetTypeID() {
                let (bytes, length) = (CFDataGetBytePtr(self.0), CFDataGetLength(self.0));
                if bytes.is_null() || length <= 0 {
                    return None;
                }
                let bytes = std::slice::from_raw_parts(bytes, length as usize);
                return Some(
                    String::from_utf8_lossy(bytes)
                        .trim_matches('\0')
                        .to_string(),
                );
            }
        }
        None
    }

    fn number(&self) -> Option<i64> {
        let mut value: i64 = 0;
        // SAFETY: checked to be a number, and `out` is an i64 as SINT64 says.
        let read = unsafe {
            CFGetTypeID(self.0) == CFNumberGetTypeID()
                && CFNumberGetValue(self.0, SINT64, (&mut value as *mut i64).cast()) != 0
        };
        read.then_some(value)
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        // SAFETY: created or copied by this code, and released exactly once.
        unsafe { CFRelease(self.0) }
    }
}

/// One property of the first IO registry service of `class`.
fn property(class: &str, key: &str) -> Option<Owned> {
    let class = CString::new(class).ok()?;
    let key = Owned::string(key)?;
    // SAFETY: `IOServiceGetMatchingService` consumes the matching dictionary,
    // the service is released below, and the property is owned by the caller.
    unsafe {
        let matching = IOServiceMatching(class.as_ptr());
        if matching.is_null() {
            return None;
        }
        let service = IOServiceGetMatchingService(0, matching);
        if service == 0 {
            return None;
        }
        let value = IORegistryEntryCreateCFProperty(service, key.0, std::ptr::null(), 0);
        IOObjectRelease(service);
        Owned::new(value)
    }
}

fn text_property(class: &str, key: &str) -> String {
    property(class, key)
        .and_then(|value| value.text())
        .map(|text| text.trim().to_string())
        .unwrap_or_default()
}

/// A string `sysctl`, or empty.
pub fn sysctl_text(name: &str) -> String {
    let Ok(name) = CString::new(name) else {
        return String::new();
    };
    let mut buffer = [0u8; 256];
    let mut length = buffer.len();
    // SAFETY: the buffer is ours and `length` is its size going in.
    let answered = unsafe {
        libc::sysctlbyname(
            name.as_ptr(),
            buffer.as_mut_ptr().cast(),
            &mut length,
            std::ptr::null_mut(),
            0,
        )
    } == 0;
    if !answered {
        return String::new();
    }
    String::from_utf8_lossy(&buffer[..length.min(buffer.len())])
        .trim_matches('\0')
        .trim()
        .to_string()
}

/// An integer `sysctl`, whichever of the two widths the kernel answers in.
pub fn sysctl_number(name: &str) -> Option<u64> {
    let name = CString::new(name).ok()?;
    let mut buffer = [0u8; 8];
    let mut length = buffer.len();
    // SAFETY: as in `sysctl_text`.
    let answered = unsafe {
        libc::sysctlbyname(
            name.as_ptr(),
            buffer.as_mut_ptr().cast(),
            &mut length,
            std::ptr::null_mut(),
            0,
        )
    } == 0;
    match (answered, length) {
        (true, 8) => Some(u64::from_ne_bytes(buffer)),
        (true, 4) => Some(u32::from_ne_bytes(buffer[..4].try_into().ok()?).into()),
        _ => None,
    }
}

/// Changes on every boot, as Linux's `boot_id` does.
pub fn boot_id() -> String {
    sysctl_text("kern.bootsessionuuid")
}

/// `macOS 27.0.1`, or empty.
pub fn os_release() -> String {
    match sysctl_text("kern.osproductversion") {
        version if version.is_empty() => version,
        version => format!("macOS {version}"),
    }
}

pub fn memory_bytes() -> u64 {
    sysctl_number("hw.memsize").unwrap_or(0)
}

/// The hardware UUID: the same after a reboot and after a reinstall.
pub fn platform_uuid() -> String {
    text_property("IOPlatformExpertDevice", "IOPlatformUUID")
}

/// The serial number, or empty when the registry did not answer. Never the UUID
/// in its place: the ledger compares the print made of it exactly, so a second
/// source would read as another machine and deny the node.
pub fn serial_number() -> String {
    text_property("IOPlatformExpertDevice", "IOPlatformSerialNumber")
}

/// The Metal GPU: its model and core count.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Gpu {
    pub model: String,
    pub cores: u32,
}

/// The GPU, or `None` where the registry names none (a virtual machine).
pub fn gpu() -> Option<Gpu> {
    let model = text_property("IOAccelerator", "model");
    if model.is_empty() {
        return None;
    }
    let cores = property("IOAccelerator", "gpu-core-count")
        .and_then(|value| value.number())
        .and_then(|count| u32::try_from(count).ok())
        .unwrap_or(0);
    Some(Gpu { model, cores })
}

/// An interface's MTU and link state, what `facts` reads from
/// `/sys/class/net` on Linux.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Link {
    pub mtu: u32,
    pub is_up: bool,
}

/// `struct ifmediareq`, which the kernel's header packs to four bytes.
#[repr(C, packed(4))]
struct MediaRequest {
    name: [c_char; libc::IFNAMSIZ],
    current: c_int,
    mask: c_int,
    status: c_int,
    active: c_int,
    count: c_int,
    list: *mut c_int,
}

/// `_IOWR('i', 56, struct ifmediareq)`.
const SIOCGIFMEDIA: libc::c_ulong =
    0xC000_0000 | ((std::mem::size_of::<MediaRequest>() as libc::c_ulong) << 16) | 0x6938;
const MEDIA_STATUS_VALID: c_int = 1;
const MEDIA_ACTIVE: c_int = 2;

/// Whether a cable or a radio link is there. `None` for an interface with no
/// medium to ask about (loopback, a tunnel).
fn carrier(socket: c_int, name: &CStr) -> Option<bool> {
    // SAFETY: all-zero is a valid request, and a null list asks for no list.
    let mut request: MediaRequest = unsafe { std::mem::zeroed() };
    let bytes = name.to_bytes();
    if bytes.len() >= libc::IFNAMSIZ {
        return None;
    }
    let mut wanted = [0 as c_char; libc::IFNAMSIZ];
    for (slot, byte) in wanted.iter_mut().zip(bytes) {
        *slot = *byte as c_char;
    }
    request.name = wanted;
    // SAFETY: the request is the structure SIOCGIFMEDIA is defined over.
    if unsafe { libc::ioctl(socket, SIOCGIFMEDIA, &mut request) } != 0 {
        return None;
    }
    let status = request.status;
    (status & MEDIA_STATUS_VALID != 0).then_some(status & MEDIA_ACTIVE != 0)
}

/// Every interface's MTU and link state, by name.
///
/// `IFF_RUNNING` alone will not do: a Mac sets it on Ethernet and Thunderbolt
/// ports with nothing plugged in, so the medium is asked first.
pub fn links() -> BTreeMap<String, Link> {
    let mut found = BTreeMap::new();
    let mut head: *mut libc::ifaddrs = std::ptr::null_mut();
    // SAFETY: the list is freed below, and every pointer is null-checked before
    // it is read. The socket is only a handle for the ioctl.
    unsafe {
        if libc::getifaddrs(&mut head) != 0 {
            return found;
        }
        let socket = libc::socket(libc::AF_INET, libc::SOCK_DGRAM, 0);
        let mut cursor = head;
        while !cursor.is_null() {
            let entry = &*cursor;
            cursor = entry.ifa_next;
            if entry.ifa_name.is_null() || entry.ifa_addr.is_null() {
                continue;
            }
            if i32::from((*entry.ifa_addr).sa_family) != libc::AF_LINK {
                continue;
            }
            let name = CStr::from_ptr(entry.ifa_name);
            let mtu = match entry.ifa_data.is_null() {
                true => 0,
                false => (*entry.ifa_data.cast::<libc::if_data>()).ifi_mtu,
            };
            let flags = entry.ifa_flags as c_int;
            let running = flags & libc::IFF_UP != 0 && flags & libc::IFF_RUNNING != 0;
            let is_up = running && carrier(socket, name).unwrap_or(true);
            found.insert(name.to_string_lossy().into_owned(), Link { mtu, is_up });
        }
        if socket >= 0 {
            libc::close(socket);
        }
        libc::freeifaddrs(head);
    }
    found
}

/// The kind of a Mac's interface where its name says more here than on Linux.
/// macOS makes `bridge0` for its Thunderbolt ports; a virtual machine's bridges
/// start at `bridge100`. Pure.
pub fn interface_kind(name: &str) -> Option<&'static str> {
    match name {
        "lo0" => Some("loopback"),
        "bridge0" => Some("thunderbolt"),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_kernel_answers_for_this_mac() {
        assert!(memory_bytes() >= 1 << 30);
        assert!(os_release().starts_with("macOS "), "{}", os_release());
        let boot = boot_id();
        assert_eq!(boot.len(), 36, "{boot}");
        assert_eq!(boot, boot_id());
    }

    #[test]
    fn the_hardware_is_identified_and_the_answer_does_not_move() {
        assert_eq!(platform_uuid().len(), 36);
        assert_eq!(serial_number(), serial_number());
    }

    #[test]
    fn a_name_nothing_has_reads_as_nothing() {
        assert_eq!(sysctl_text("kern.no_such_thing"), "");
        assert_eq!(sysctl_number("kern.no_such_thing"), None);
        assert_eq!(text_property("NoSuchClass", "model"), "");
        assert_eq!(text_property("IOPlatformExpertDevice", "no-such-key"), "");
    }

    #[test]
    fn a_gpu_that_is_there_has_a_model() {
        // A CI runner is a virtual machine and may have none.
        if let Some(gpu) = gpu() {
            assert!(!gpu.model.is_empty());
        }
    }

    #[test]
    fn loopback_is_up_and_has_an_mtu() {
        let links = links();
        let loopback = links.get("lo0").expect("every Mac has lo0");
        assert!(loopback.is_up);
        assert!(loopback.mtu >= 1500);
    }

    #[test]
    fn the_media_request_is_the_size_the_kernel_expects() {
        assert_eq!(std::mem::size_of::<MediaRequest>(), 44);
        assert_eq!(SIOCGIFMEDIA, 0xC02C_6938);
    }

    #[test]
    fn only_the_thunderbolt_bridge_is_called_one() {
        assert_eq!(interface_kind("bridge0"), Some("thunderbolt"));
        assert_eq!(interface_kind("bridge100"), None);
        assert_eq!(interface_kind("lo0"), Some("loopback"));
        assert_eq!(interface_kind("en0"), None);
    }
}
