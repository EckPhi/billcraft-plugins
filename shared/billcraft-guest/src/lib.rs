//! Host calls and memory handling shared by the Wasm plugins in `src/`.
//!
//! This crate is compiled into each plugin and is not published as a plugin itself.
//! Use [`exporter!`], [`supplier!`] or [`financial!`] once per plugin to export its Wasm entry points.
pub mod exporter;
pub mod financial;
pub mod supplier;

/// Allocates a buffer that the host fills. Each operation runs in a fresh instance, so it is
/// never freed.
#[doc(hidden)]
pub fn allocate(len: usize) -> *mut u8 {
    Box::leak(vec![0; len].into_boxed_slice()).as_mut_ptr()
}

/// Packs the output pointer into the high 32 bits and the length into the low 32 bits.
#[doc(hidden)]
pub fn pack(output: Vec<u8>) -> u64 {
    let output = Box::leak(output.into_boxed_slice());
    ((output.as_ptr() as u64) << 32) | output.len() as u64
}

/// Exports `alloc` and `invoke` for a function that maps an operation and its input to output.
#[doc(hidden)]
#[macro_export]
macro_rules! entry_points {
    ($run:expr) => {
        // Check the plugin's functions in native builds too, where there is nothing to export.
        #[cfg(not(target_arch = "wasm32"))]
        const _: fn(i32, &[u8]) -> Vec<u8> = $run;

        #[cfg(target_arch = "wasm32")]
        const _: () = {
            #[no_mangle]
            pub extern "C" fn alloc(len: usize) -> *mut u8 {
                $crate::allocate(len)
            }

            #[no_mangle]
            pub unsafe extern "C" fn invoke(operation: i32, input: *const u8, len: usize) -> u64 {
                $crate::pack($run(operation, std::slice::from_raw_parts(input, len)))
            }
        };
    };
}
