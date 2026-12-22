# The EDU guest must obey the same target-kernel code generation contract.
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
OUT := $(ROOT)/target/vm-module
.DEFAULT_GOAL := flags
# EDU tests use the native product and the target kernel mitigation policy.
# The guest stack and register verifier only understands x86-64.
override NV_RS_ARCH := x86_64
override RUST_KERNEL_TARGET := x86_64-unknown-none
override VGX_BUILD :=
override VGX_KVM_BUILD :=
override VGX_DEVICE_VM_BUILD :=
$(foreach var,$(filter NV_RS_KERNEL_%,$(.VARIABLES)),$(eval override undefine $(var)))
RUST_RECEIPT_DIR ?= $(OUT)/build-product
include $(ROOT)/utils.mk

RUST_GUEST_FLAGS := $(filter-out --crate-type=lib --emit=obj,$(RUST_KERNEL_FLAGS)) \
    --cfg=nv_rs_edu_guest -C embed-bitcode=yes \
    -C llvm-args=--max-store-memcpy=4096 -C llvm-args=--max-store-memset=4096

# Only the shell builder owns the shared output directory and its lock.
.PHONY: flags
flags: $(NV_RS_ARM_SYSROOT_READY)
	@test /proc/self/fd/9 -ef "$(OUT)/.build.lock" || { echo "Run build_guest_test.sh to lock the output directory" >&2; exit 1; }
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUST_GUEST_FLAGS)) > "$(OUT)/rust-flags.txt"
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUSTC)) > "$(OUT)/rust-compiler.txt"
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUSTC_BOOTSTRAP)) > "$(OUT)/rust-bootstrap.txt"
