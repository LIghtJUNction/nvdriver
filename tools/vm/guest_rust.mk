# The EDU guest must obey the same target-kernel code generation contract.
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST)))/../..)
OUT := $(ROOT)/target/vm-module
.DEFAULT_GOAL := all
RUST_RECEIPT_DIR ?= $(OUT)/build-product
include $(ROOT)/utils.mk

RUST_GUEST_FLAGS := $(filter-out --crate-type=lib --emit=obj,$(RUST_KERNEL_FLAGS)) \
    --cfg=nv_rs_edu_guest -C embed-bitcode=yes \
    -C llvm-args=--max-store-memcpy=4096 -C llvm-args=--max-store-memset=4096

# Keep standalone builds usable without the shell cache. The incremental
# builder only requests flags so it can publish each stage atomically.
.PHONY: all flags
all: flags
	"$(RUSTC)" $(RUST_GUEST_FLAGS) --crate-name nv_rs_abi --crate-type=rlib "$(ROOT)/src/common/abi/src/lib.rs" -o "$(OUT)/libnv_rs_abi.rlib"
	"$(RUSTC)" $(RUST_GUEST_FLAGS) --crate-name nv_rs_core --crate-type=rlib "$(ROOT)/src/nvidia/src/lib.rs" --extern nv_rs_abi="$(OUT)/libnv_rs_abi.rlib" -o "$(OUT)/libnv_rs_core.rlib"
	"$(RUSTC)" $(RUST_GUEST_FLAGS) --crate-name vm_rust_backing --crate-type=staticlib -C lto=fat "$(ROOT)/tests/vm/rust_backing.rs" --extern nv_rs_abi="$(OUT)/libnv_rs_abi.rlib" --extern nv_rs_core="$(OUT)/libnv_rs_core.rlib" -L dependency="$(OUT)" -o "$(OUT)/libvm_rust_backing.a"

flags:
	@mkdir -p "$(OUT)"
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUST_GUEST_FLAGS)) > "$(OUT)/rust-flags.txt"
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUSTC)) > "$(OUT)/rust-compiler.txt"
	@printf '%s\n' $(call nv_rs_shell_quote,$(RUSTC_BOOTSTRAP)) > "$(OUT)/rust-bootstrap.txt"
