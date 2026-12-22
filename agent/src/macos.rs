//! What a Mac says about itself, read from the kernel and the IO registry (#517).
//!
//! Facts are collected on the heartbeat, so nothing here starts a process:
//! `sw_vers`, `system_profiler` and `ioreg` print what `sysctl` and IOKit
//! answer directly. Anything that cannot be read is empty or `None`, never a
//! guess and never an error.

use std::collections::{BTreeMap, HashMap};
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::sync::Mutex;
use std::time::{Duration, Instant};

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
    fn CFDictionaryGetTypeID() -> usize;
    fn CFDictionaryGetValue(d: CFTypeRef, key: CFTypeRef) -> CFTypeRef;
    fn CFArrayGetTypeID() -> usize;
    fn CFArrayGetCount(a: CFTypeRef) -> isize;
    fn CFArrayGetValueAtIndex(a: CFTypeRef, index: isize) -> CFTypeRef;
    fn CFRetain(object: CFTypeRef) -> CFTypeRef;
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
    fn IOObjectConformsTo(object: IoObject, class: *const c_char) -> u32;
    fn IORegistryEntryCreateIterator(
        entry: IoObject,
        plane: *const c_char,
        options: u32,
        iterator: *mut IoObject,
    ) -> c_int;
    fn IOIteratorNext(iterator: IoObject) -> IoObject;
}

#[link(name = "Metal", kind = "framework")]
extern "C" {
    fn MTLCreateSystemDefaultDevice() -> *mut c_void;
}

#[link(name = "objc")]
extern "C" {
    fn sel_registerName(name: *const c_char) -> *const c_void;
    fn objc_msgSend();
    fn objc_release(object: *mut c_void);
}

const ITERATE_RECURSIVELY: u32 = 1;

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

impl Owned {
    /// A value inside this dictionary, kept alive on its own.
    fn get(&self, key: &str) -> Option<Owned> {
        let key = Owned::string(key)?;
        // SAFETY: checked to be a dictionary; what it returns is borrowed from
        // it, so it is retained before it is owned.
        unsafe {
            if CFGetTypeID(self.0) != CFDictionaryGetTypeID() {
                return None;
            }
            let value = CFDictionaryGetValue(self.0, key.0);
            (!value.is_null()).then(|| Owned(CFRetain(value)))
        }
    }

    /// The members of this array, each kept alive on its own.
    fn items(&self) -> Vec<Owned> {
        // SAFETY: as in `get`.
        unsafe {
            if CFGetTypeID(self.0) != CFArrayGetTypeID() {
                return Vec::new();
            }
            (0..CFArrayGetCount(self.0))
                .map(|index| CFArrayGetValueAtIndex(self.0, index))
                .filter(|value| !value.is_null())
                .map(|value| Owned(CFRetain(value)))
                .collect()
        }
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        // SAFETY: created or copied by this code, and released exactly once.
        unsafe { CFRelease(self.0) }
    }
}

/// An IO registry entry, released when it goes.
struct Entry(IoObject);

impl Drop for Entry {
    fn drop(&mut self) {
        // SAFETY: returned to this code with a reference, released once.
        unsafe { IOObjectRelease(self.0) };
    }
}

impl Entry {
    /// The first service of `class`.
    fn service(class: &str) -> Option<Entry> {
        let class = CString::new(class).ok()?;
        // SAFETY: `IOServiceGetMatchingService` consumes the dictionary.
        let service = unsafe {
            let matching = IOServiceMatching(class.as_ptr());
            if matching.is_null() {
                return None;
            }
            IOServiceGetMatchingService(0, matching)
        };
        (service != 0).then(|| Entry(service))
    }

    fn property(&self, key: &str) -> Option<Owned> {
        let key = Owned::string(key)?;
        // SAFETY: the entry is alive, and the property is the caller's to own.
        Owned::new(unsafe { IORegistryEntryCreateCFProperty(self.0, key.0, std::ptr::null(), 0) })
    }

    /// Everything of `class` under this entry.
    fn descendants(&self, class: &str) -> Vec<Entry> {
        let Ok(class) = CString::new(class) else {
            return Vec::new();
        };
        let mut iterator: IoObject = 0;
        // SAFETY: the plane is a NUL-terminated name, and the iterator is
        // released when `walk` goes.
        let made = unsafe {
            IORegistryEntryCreateIterator(
                self.0,
                c"IOService".as_ptr(),
                ITERATE_RECURSIVELY,
                &mut iterator,
            )
        };
        if made != 0 || iterator == 0 {
            return Vec::new();
        }
        let walk = Entry(iterator);
        let mut found = Vec::new();
        loop {
            // SAFETY: each entry comes with a reference `Entry` releases.
            let next = unsafe { IOIteratorNext(walk.0) };
            if next == 0 {
                return found;
            }
            let entry = Entry(next);
            if unsafe { IOObjectConformsTo(entry.0, class.as_ptr()) } != 0 {
                found.push(entry);
            }
        }
    }
}

/// One property of the first IO registry service of `class`.
fn property(class: &str, key: &str) -> Option<Owned> {
    Entry::service(class)?.property(key)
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

/// The host's memory, as Activity Monitor adds it up.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Memory {
    pub total: u64,
    pub used: u64,
    pub wired: u64,
    pub compressed: u64,
}

/// `host_statistics64`. Used is what cannot be dropped: wired, compressed, and
/// the applications' own pages but for those they marked purgeable. The file
/// cache is available, as `MemAvailable` counts it on Linux.
#[allow(deprecated)] // libc points at the `mach2` crate, which this needs one call of.
pub fn memory() -> Option<Memory> {
    // SAFETY: all-zero is a valid `vm_statistics64`, and `count` is its size in
    // the units the call counts in.
    let stats = unsafe {
        let mut stats: libc::vm_statistics64 = std::mem::zeroed();
        let mut count = libc::HOST_VM_INFO64_COUNT;
        let answered = libc::host_statistics64(
            libc::mach_host_self(),
            libc::HOST_VM_INFO64,
            (&mut stats as *mut libc::vm_statistics64).cast(),
            &mut count,
        );
        if answered != libc::KERN_SUCCESS {
            return None;
        }
        stats
    };
    // SAFETY: no pointers and no preconditions.
    let page = u64::try_from(unsafe { libc::sysconf(libc::_SC_PAGESIZE) }).ok()?;
    let total = memory_bytes();
    if total == 0 {
        return None;
    }
    let bytes = |pages: u32| u64::from(pages) * page;
    let applications =
        bytes(stats.internal_page_count).saturating_sub(bytes(stats.purgeable_count));
    let wired = bytes(stats.wire_count);
    let compressed = bytes(stats.compressor_page_count);
    Some(Memory {
        total,
        used: (applications + wired + compressed).min(total),
        wired,
        compressed,
    })
}

/// `struct xsw_usage`, what `vm.swapusage` answers.
#[repr(C)]
struct SwapUsage {
    total: u64,
    available: u64,
    used: u64,
    page_size: u32,
    encrypted: u32,
}

pub fn swap_used_bytes() -> Option<u64> {
    // SAFETY: all-zero is a valid `xsw_usage`, and `length` is its size.
    unsafe {
        let mut usage: SwapUsage = std::mem::zeroed();
        let mut length = std::mem::size_of::<SwapUsage>();
        let answered = libc::sysctlbyname(
            c"vm.swapusage".as_ptr(),
            (&mut usage as *mut SwapUsage).cast(),
            &mut length,
            std::ptr::null_mut(),
            0,
        );
        (answered == 0 && length == std::mem::size_of::<SwapUsage>()).then_some(usage.used)
    }
}

/// 1 normal, 2 warning, 4 critical.
pub fn pressure_level() -> Option<u32> {
    sysctl_number("kern.memorystatus_vm_pressure_level").and_then(|n| u32::try_from(n).ok())
}

/// The percentage of memory the kernel counts as available.
pub fn available_percent() -> Option<u32> {
    sysctl_number("kern.memorystatus_level").and_then(|n| u32::try_from(n).ok())
}

pub fn load_average() -> Option<f64> {
    let mut averages = [0f64; 1];
    // SAFETY: one slot is offered and one is asked for.
    (unsafe { libc::getloadavg(averages.as_mut_ptr(), 1) } == 1).then_some(averages[0])
}

/// `(total, used, free)` of the filesystem at `mount`. A Mac's volumes share
/// one container, so what is used is what the container no longer has, not what
/// this volume wrote.
pub fn disk(mount: &str) -> Option<(u64, u64, u64)> {
    let path = CString::new(mount).ok()?;
    // SAFETY: all-zero is a valid `statfs`, filled in by the call.
    let stat = unsafe {
        let mut stat: libc::statfs = std::mem::zeroed();
        if libc::statfs(path.as_ptr(), &mut stat) != 0 {
            return None;
        }
        stat
    };
    let block = u64::from(stat.f_bsize);
    let total = stat.f_blocks * block;
    Some((
        total,
        total.saturating_sub(stat.f_bfree * block),
        stat.f_bavail * block,
    ))
}

/// What the GPU is doing.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct GpuActivity {
    pub utilization_percent: Option<f64>,
    pub in_use_bytes: Option<u64>,
    pub working_set_bytes: Option<u64>,
    pub wired_limit_mb: Option<u32>,
}

pub fn gpu_activity() -> GpuActivity {
    let counters = property("IOAccelerator", "PerformanceStatistics");
    let counter = |key: &str| counters.as_ref()?.get(key)?.number();
    GpuActivity {
        utilization_percent: counter("Device Utilization %").map(|n| n as f64),
        in_use_bytes: counter("In use system memory").and_then(|n| u64::try_from(n).ok()),
        working_set_bytes: working_set_bytes(),
        wired_limit_mb: sysctl_number("iogpu.wired_limit_mb").and_then(|n| u32::try_from(n).ok()),
    }
}

/// Metal's `recommendedMaxWorkingSetSize`. Asked of a new device each time: it
/// follows `iogpu.wired_limit_mb`, which can change under a running agent.
fn working_set_bytes() -> Option<u64> {
    // SAFETY: the device is returned retained and released once; the selector
    // names a property every MTLDevice has, read as the NSUInteger-sized
    // integer it is declared as.
    let bytes = unsafe {
        let device = MTLCreateSystemDefaultDevice();
        if device.is_null() {
            return None;
        }
        let read: unsafe extern "C" fn(*mut c_void, *const c_void) -> u64 =
            std::mem::transmute(objc_msgSend as unsafe extern "C" fn());
        let bytes = read(
            device,
            sel_registerName(c"recommendedMaxWorkingSetSize".as_ptr()),
        );
        objc_release(device);
        bytes
    };
    (bytes > 0).then_some(bytes)
}

/// One process's share of the GPU's time since the last reading.
#[derive(Debug, Clone, PartialEq)]
pub struct GpuUser {
    pub pid: u32,
    pub name: String,
    pub percent: f64,
}

/// This user's own cache folder, under `/var/folders`.
pub fn user_cache_dir() -> Option<std::path::PathBuf> {
    let mut text = [0_u8; 1024];
    // SAFETY: the buffer is as long as it is said to be, and `confstr` ends
    // what it writes with a NUL inside it.
    let length = unsafe {
        libc::confstr(
            libc::_CS_DARWIN_USER_CACHE_DIR,
            text.as_mut_ptr().cast(),
            text.len(),
        )
    };
    // Counting the NUL; more than fits means it was cut short.
    if length < 2 || length > text.len() {
        return None;
    }
    let path = std::str::from_utf8(&text[..length - 1]).ok()?;
    Some(std::path::PathBuf::from(path))
}

/// What a process keeps in memory, its mapped files included.
///
/// Not its "footprint", the figure Activity Monitor shows: an engine maps its
/// weights from the model's file, and the footprint leaves those out. On an M6
/// with a 609 MiB model the footprint was 547 MiB, the resident size 1212, and
/// the GPU's memory in use had grown by 1205.
pub fn resident_bytes(pid: u32) -> Option<u64> {
    let pid = libc::c_int::try_from(pid).ok()?;
    let size = libc::c_int::try_from(std::mem::size_of::<libc::proc_taskinfo>()).ok()?;
    // SAFETY: all-zero is a valid `proc_taskinfo`, and `size` is its size.
    let info = unsafe {
        let mut info: libc::proc_taskinfo = std::mem::zeroed();
        let read = libc::proc_pidinfo(
            pid,
            libc::PROC_PIDTASKINFO,
            0,
            (&mut info as *mut libc::proc_taskinfo).cast(),
            size,
        );
        if read != size {
            return None;
        }
        info
    };
    (info.pti_resident_size > 0).then_some(info.pti_resident_size)
}

/// The GPU time each process has used so far, in nanoseconds.
type GpuTimes = HashMap<(u32, String), u64>;

fn gpu_times() -> GpuTimes {
    let mut times = GpuTimes::new();
    let Some(gpu) = Entry::service("IOAccelerator") else {
        return times;
    };
    for client in gpu.descendants("AGXDeviceUserClient") {
        let creator = client
            .property("IOUserClientCreator")
            .and_then(|value| value.text())
            .and_then(|text| parse_creator(&text));
        let Some(creator) = creator else { continue };
        let used: u64 = client
            .property("AppUsage")
            .map(|usage| usage.items())
            .unwrap_or_default()
            .iter()
            .filter_map(|usage| usage.get("accumulatedGPUTime")?.number())
            .filter_map(|time| u64::try_from(time).ok())
            .sum();
        *times.entry(creator).or_default() += used;
    }
    times
}

/// `pid 450, WindowServer`. Pure.
fn parse_creator(text: &str) -> Option<(u32, String)> {
    let (pid, name) = text.strip_prefix("pid ")?.split_once(", ")?;
    Some((pid.parse().ok()?, name.trim().to_string()))
}

/// Who used the GPU between two readings, the busiest first. A process that is
/// new, or whose count went back because one of its queues closed, has no share
/// to give yet. Pure.
fn shares(before: &GpuTimes, now: &GpuTimes, elapsed: Duration) -> Vec<GpuUser> {
    let nanos = elapsed.as_nanos() as f64;
    if nanos <= 0.0 {
        return Vec::new();
    }
    let mut users: Vec<GpuUser> = now
        .iter()
        .filter_map(|((pid, name), used)| {
            let since = used.checked_sub(*before.get(&(*pid, name.clone()))?)?;
            let percent = (since as f64 / nanos * 1000.0).round() / 10.0;
            (percent > 0.0).then(|| GpuUser {
                pid: *pid,
                name: name.clone(),
                percent: percent.min(100.0),
            })
        })
        .collect();
    users.sort_by(|a, b| b.percent.total_cmp(&a.percent).then(a.pid.cmp(&b.pid)));
    users
}

/// Readings closer together than this share one answer: the node page and the
/// health sweep both ask, and a share of a few milliseconds says nothing.
const SHARE_WINDOW: Duration = Duration::from_secs(1);

/// An older reading is no baseline: averaged over the minutes nobody was
/// looking, a GPU that is busy now would read as nearly idle.
const SHARE_BASELINE_MAX: Duration = Duration::from_secs(30);

/// [`shares`] since the last call. The first, and one long after the last, has
/// nothing to compare with.
pub fn gpu_users() -> Vec<GpuUser> {
    struct Last {
        at: Instant,
        times: GpuTimes,
        users: Vec<GpuUser>,
    }
    static LAST: Mutex<Option<Last>> = Mutex::new(None);
    let mut last = LAST.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(last) = last.as_ref() {
        if last.at.elapsed() < SHARE_WINDOW {
            return last.users.clone();
        }
    }
    let times = gpu_times();
    let at = Instant::now();
    let users = last
        .as_ref()
        .filter(|last| at.duration_since(last.at) <= SHARE_BASELINE_MAX)
        .map(|last| shares(&last.times, &times, at.duration_since(last.at)))
        .unwrap_or_default();
    *last = Some(Last {
        at,
        times,
        users: users.clone(),
    });
    users
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_process_that_is_up_has_a_resident_size() {
        assert!(resident_bytes(std::process::id()).unwrap() > 1 << 20);
        assert_eq!(resident_bytes(u32::MAX), None);
    }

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

    #[test]
    fn memory_adds_up() {
        let memory = memory().expect("every Mac answers host_statistics64");
        assert_eq!(memory.total, memory_bytes());
        assert!(memory.used > 0 && memory.used <= memory.total);
        assert!(memory.wired > 0 && memory.wired < memory.total);
        assert!(swap_used_bytes().is_some());
        assert!(matches!(pressure_level(), Some(1 | 2 | 4)));
    }

    #[test]
    fn the_disk_and_the_load_are_read() {
        let (total, used, free) = disk("/").expect("every Mac has a root");
        assert!(total > 0 && used > 0 && free > 0 && used < total);
        assert_eq!(disk("/no/such/mount"), None);
        assert!(load_average().is_some());
    }

    #[test]
    fn a_client_names_its_process() {
        assert_eq!(
            parse_creator("pid 450, WindowServer"),
            Some((450, "WindowServer".to_string()))
        );
        assert_eq!(parse_creator("WindowServer"), None);
        assert_eq!(parse_creator("pid x, y"), None);
    }

    #[test]
    fn a_share_is_the_time_used_between_two_readings() {
        let at = |pairs: &[(u32, u64)]| -> GpuTimes {
            pairs
                .iter()
                .map(|(pid, ns)| ((*pid, format!("p{pid}")), *ns))
                .collect()
        };
        let second = 1_000_000_000;
        let users = shares(
            &at(&[(1, 0), (2, 5 * second), (3, 9 * second)]),
            // 1 worked half the time, 2 not at all, 3 lost a queue, 4 is new.
            &at(&[(1, second), (2, 5 * second), (3, second), (4, second)]),
            Duration::from_secs(2),
        );
        assert_eq!(
            users,
            vec![GpuUser {
                pid: 1,
                name: "p1".to_string(),
                percent: 50.0
            }]
        );
        assert!(shares(&at(&[(1, 0)]), &at(&[(1, 1)]), Duration::ZERO).is_empty());
    }
}
