//! `spark-pulse-helper gpu-settle` (#545): opens a CUDA context on every GPU
//! and closes it again.
//!
//! A CUDA client killed in the middle of work can leave a GB10 at full clock
//! and 96 % with nothing running. The next context that closes properly lets
//! the driver go back to idle. `cuInit` alone does not. It takes about 0.4 s,
//! needs no root, and is `dlopen`ed as NVML is: the driver ships the library.

use std::ffi::{c_int, c_uint, c_void, CStr};

const CUDA_LIB: &CStr = c"libcuda.so.1";
/// A wedged driver hangs a call: the kernel ends this process instead.
const LONGEST_SECONDS: c_uint = 5;

type Init = unsafe extern "C" fn(c_uint) -> c_int;
type Count = unsafe extern "C" fn(*mut c_int) -> c_int;
type Get = unsafe extern "C" fn(*mut c_int, c_int) -> c_int;
type Retain = unsafe extern "C" fn(*mut *mut c_void, c_int) -> c_int;
type Release = unsafe extern "C" fn(c_int) -> c_int;

fn ok(what: &str, code: c_int) -> Result<(), String> {
    match code {
        0 => Ok(()),
        code => Err(format!("{what} answered CUDA error {code}")),
    }
}

/// The number of GPUs settled.
pub fn settle() -> Result<usize, String> {
    // SAFETY: `alarm` only arms a timer, whose signal ends this process.
    unsafe { libc::alarm(LONGEST_SECONDS) };
    // SAFETY: a C string and a flag; the handle is kept until the process ends.
    let library = unsafe { libc::dlopen(CUDA_LIB.as_ptr(), libc::RTLD_NOW) };
    if library.is_null() {
        return Err(format!("no {}", CUDA_LIB.to_string_lossy()));
    }
    macro_rules! function {
        ($name:literal, $kind:ty) => {{
            // SAFETY: a live handle and a C string.
            let found = unsafe { libc::dlsym(library, $name.as_ptr()) };
            if found.is_null() {
                return Err(format!("no {} in it", $name.to_string_lossy()));
            }
            // SAFETY: the signature is the one cuda.h gives this name.
            unsafe { std::mem::transmute::<*mut c_void, $kind>(found) }
        }};
    }
    let init = function!(c"cuInit", Init);
    let count = function!(c"cuDeviceGetCount", Count);
    let get = function!(c"cuDeviceGet", Get);
    let retain = function!(c"cuDevicePrimaryCtxRetain", Retain);
    let release = function!(c"cuDevicePrimaryCtxRelease_v2", Release);

    let mut gpus = 0;
    let mut failed = None;
    // SAFETY: every out-pointer is to a local that outlives its call, and a
    // context is released only when it was retained.
    unsafe {
        ok("cuInit", init(0))?;
        ok("cuDeviceGetCount", count(&mut gpus))?;
        for index in 0..gpus {
            let (mut device, mut context) = (0, std::ptr::null_mut());
            // One GPU that refuses does not leave the others unsettled.
            let settled = ok("cuDeviceGet", get(&mut device, index))
                .and_then(|()| ok("cuDevicePrimaryCtxRetain", retain(&mut context, device)))
                .and_then(|()| ok("cuDevicePrimaryCtxRelease", release(device)));
            if let Err(why) = settled {
                failed.get_or_insert(format!("GPU {index}: {why}"));
            }
        }
    }
    match failed {
        Some(why) => Err(why),
        None => Ok(usize::try_from(gpus).unwrap_or(0)),
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn a_machine_without_cuda_says_so() {
        // CI and a Mac have no driver; a machine with one settles its GPUs.
        let settled = super::settle();
        // SAFETY: disarms the timer for the rest of the test run.
        unsafe { libc::alarm(0) };
        if let Err(why) = settled {
            assert!(
                why.contains("libcuda") || why.contains("CUDA error"),
                "{why}"
            );
        }
    }
}
