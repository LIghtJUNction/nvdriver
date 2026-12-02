#!/usr/bin/env python3
"""Launch a PTX kernel on AD107 and check the value it writes to device memory."""

import ctypes as c

lib = c.CDLL('libcuda.so.1')


def checked(name, args, *values):
    fn = getattr(lib, name)
    fn.argtypes = args
    fn.restype = c.c_int
    result = fn(*values)
    print(f'{name}: {result}', flush=True)
    if result:
        raise SystemExit(1)


pointer = c.c_void_p
uint = c.c_uint
u64 = c.c_uint64
ctx, module, kernel = pointer(), pointer(), pointer()
device, buffer = c.c_int(), u64()
ptx = c.create_string_buffer(b'''.version 8.0
.target sm_89
.address_size 64
.visible .entry write_answer(.param .u64 output) {
    .reg .b64 addr;
    .reg .b32 value;
    ld.param.u64 addr, [output];
    mov.u32 value, 0x51a7cafe;
    st.global.u32 [addr], value;
    ret;
}
''')
checked('cuInit', [uint], 0)
checked('cuDeviceGet', [c.POINTER(c.c_int), c.c_int], c.byref(device), 0)
checked('cuCtxCreate_v2', [c.POINTER(pointer), uint, c.c_int], c.byref(ctx), 0, device)
checked('cuModuleLoadData', [c.POINTER(pointer), pointer], c.byref(module), ptx)
checked(
    'cuModuleGetFunction', [c.POINTER(pointer), pointer, c.c_char_p],
    c.byref(kernel), module, b'write_answer',
)
checked('cuMemAlloc_v2', [c.POINTER(u64), c.c_size_t], c.byref(buffer), 4)
arguments = (pointer * 1)(c.cast(c.byref(buffer), pointer))
checked(
    'cuLaunchKernel',
    [pointer, uint, uint, uint, uint, uint, uint, uint, pointer, c.POINTER(pointer), c.POINTER(pointer)],
    kernel, 1, 1, 1, 1, 1, 1, 0, None, arguments, None,
)
checked('cuCtxSynchronize', [])
answer = c.c_uint32()
checked('cuMemcpyDtoH_v2', [pointer, u64, c.c_size_t], c.byref(answer), buffer, 4)
checked('cuMemFree_v2', [u64], buffer)
checked('cuModuleUnload', [pointer], module)
checked('cuCtxDestroy_v2', [pointer], ctx)
print(f'GPU result: 0x{answer.value:08x}')
raise SystemExit(answer.value != 0x51a7cafe)
