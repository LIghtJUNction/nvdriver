#!/usr/bin/env python3
"""Reject unsupported Rust module code generation before starting a guest."""
from pathlib import Path
import subprocess,re,json,hashlib,shutil,os
R=Path(__file__).resolve().parents[2];O=R/'target/vm-module';obj=O/'rust_backing.o_binary';module=O/'nv_rs_edu_test.ko'
def run(*args):return subprocess.check_output(args,text=True,env=dict(os.environ,LC_ALL='C'))
assembly=run('objdump','-dr',str(obj));relocations=run('readelf','-Wr',str(module));sections=run('readelf','-SW',str(obj));fn='';frames={};pushes={}
for line in assembly.splitlines():
 m=re.search(r'<([^>]+)>:',line)
 if m:fn=m.group(1)
 m=re.search(r'sub\s+\$0x([0-9a-f]+),%rsp',line)
 if m:frames[fn]=frames.get(fn,0)+int(m.group(1),16)
 if re.search(r'\bpush\s',line):pushes[fn]=pushes.get(fn,0)+8
# Conservative static accounting: reserve all fixed subtractions and pushes in
# a function. This is not a whole-call-chain stack proof; fixed prologues and
# no dynamic stack adjustment are separately checked for this guest image.
all_fns=set(frames)|set(pushes);usage={f:frames.get(f,0)+pushes.get(f,0) for f in all_fns};maximum=max(usage.values(),default=0)
dynamic=bool(re.search(r'\bsub\s+%[^,]+,%rsp',assembly))
checks={'no_unsupported_GOT_relocations':'GOT' not in relocations,'no_SIMD_x87_registers':not re.search(r'%(?:[xyz]mm\d+|mm\d+|st(?:\(|\b))',assembly),'no_Rust_unwind_sections':not re.search(r'\.eh_frame|\.gcc_except_table',sections),'bounded_fixed_function_stack':maximum<=1024,'no_dynamic_RSP_subtraction':not dynamic,'entrypoint_present':'vm_rust_backing' in run('nm','--defined-only',str(obj))}
# Read the actual make recipe inputs, including utils.mk kernel hardening.
flags=(O/'rust-flags.txt').read_text().strip()
compiler_name=(O/'rust-compiler.txt').read_text().strip()
compiler=Path(shutil.which(compiler_name) or compiler_name).resolve()
config_path=Path(os.environ.get('KERNEL_OUTPUT',f'/lib/modules/{os.uname().release}/build'))/'.config'
config=config_path.read_text()
ibt='CONFIG_X86_KERNEL_IBT=y' in config
rethunk=any(n+'=y' in config for n in ('CONFIG_MITIGATION_RETHUNK','CONFIG_RETHUNK'))
retpoline=any(n+'=y' in config for n in ('CONFIG_MITIGATION_RETPOLINE','CONFIG_RETPOLINE'))
checks['target_kernel_ibt_flags']=not ibt or ('-Z cf-protection=branch' in flags and '-C jump-tables=no' in flags)
checks['no_naked_ret_under_rethunk']=not rethunk or not re.search(r'\tretq?\b',assembly)
checks['no_bare_indirect_branch_under_retpoline']=not retpoline or not re.search(r'\t(?:callq?|jmpq?)\s+\*',assembly)
d={'passed':all(checks.values()),'checks':checks,'largest_conservative_function_stack_bytes':maximum,'fixed_frame_bytes':frames,'conservative_frame_bytes':usage,'compiler':{'path':str(compiler),'sha256':hashlib.sha256(compiler.read_bytes()).hexdigest(),'version':run(str(compiler),'-vV')},'flags':flags,'module_sha256':hashlib.sha256(module.read_bytes()).hexdigest(),'rust_object_sha256':hashlib.sha256(obj.read_bytes()).hexdigest(),'scope':'Guest-only image structure/codegen checks. Runtime success is recorded separately. Per-function bound is not a full call-chain proof.'}
(R/'reports/vm-rust-object-validation.json').write_text(json.dumps(d,indent=2)+'\n');print('Guest Rust object validation:',checks,'maxframe=',maximum);assert d['passed']
