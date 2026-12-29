# Copyright (c) 2026 Patrick Ostler
#
# This software is licensed under the PolyForm Noncommercial License 1.0.0.
# You may use, modify, and distribute this software for non-commercial purposes.
# For commercial licensing, please contact the author.
#
# See https://polyformproject.org/licenses/noncommercial/1.0.0/ for details.

import re
import subprocess
import os
import tempfile
from contextlib import contextmanager
# import concurrent.futures
import signal
import threading
import uuid

reasoning_mode = False

def _reap_zombies_in_pgid(pgid):
    """Non-blocking reaping of zombies belonging to a process group."""
    try:
        while True:
            pid, _ = os.waitpid(-pgid, os.WNOHANG)
            if pid == 0:
                break
    except ChildProcessError:
        pass


def run_in_memory_limited_cgroup(cmd, cwd=None, mem_limit="14G", timeout=None,
                                 capture_output=True, text=True):
    """
    Run a command inside a memory-limited cgroup using cgexec + unshare.
    
    - cgexec ensures the process (and children) are placed in the cgroup.
    - unshare --fork --pid protects against orphan processes escaping
      to the container's PID 1.
    """
    name = f"limited_{uuid.uuid4().hex[:8]}"

    # Create and configure the cgroup
    subprocess.run(["cgcreate", "-g", f"memory:{name}"], check=True)
    subprocess.run(["cgset", "-r", f"memory.max={mem_limit}", name], check=True)
    subprocess.run(["cgset", "-r", "memory.oom.group=1", name], check=True)

    # Build the command: cgexec + unshare wrapper + original command
    full_cmd = [
        "cgexec", "-g", f"memory:{name}",
        "unshare", "--fork", "--pid", "--mount-proc"
    ] + cmd

    proc = subprocess.Popen(
        full_cmd,
        cwd=cwd,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
        text=text,
        start_new_session=True,
    )

    pgid = os.getpgid(proc.pid)

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        _reap_zombies_in_pgid(pgid)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

    except subprocess.TimeoutExpired as e:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
        e.stdout = stdout or ""
        e.stderr = stderr or ""
        _reap_zombies_in_pgid(pgid)
        raise

    finally:
        _reap_zombies_in_pgid(pgid)
        # Clean up the cgroup properly
        subprocess.run(["cgdelete", "-g", f"memory:{name}"], check=False)

@contextmanager
def temp_test_env(base_name, generated_code, test_code, ref_code):
    """
    Context manager to create temporary files for a single test run.
    Automatically cleans up after use.
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        # Create file paths in temporary directory
        gen_path = os.path.join(tmpdir, f"{base_name}_generated.sv")
        test_path = os.path.join(tmpdir, f"{base_name}_test.sv")
        ref_path = os.path.join(tmpdir, f"{base_name}_ref.sv")
        
        # Write code strings to temporary files
        with open(gen_path, 'w') as f:
            f.write(generated_code)
        with open(test_path, 'w') as f:
            f.write(test_code)
        with open(ref_path, 'w') as f:
            f.write(ref_code)
        
        # Yield the temporary directory and file paths
        yield {
            'dir': tmpdir,
            'gen': gen_path,
            'test': test_path,
            'ref': ref_path
        }

def run_iverilog_test(base_name, tmp_env):
    """
    Run iVerilog test in a temporary environment and capture outputs.
    """
    output_str = f"Testing {base_name} with iverilog\n"
    gen, test, ref = tmp_env['gen'], tmp_env['test'], tmp_env['ref']
    
    # Compile phase
    compile_cmd = [
        'iverilog',
        '-Wall', '-Winfloop', '-Wno-timescale', '-g2012', '-s', 'tb',
        '-o', base_name,
        gen, test, ref  # Use temporary files
    ]
    
    try:
        compile_result = run_in_memory_limited_cgroup(
            compile_cmd,
            cwd=tmp_env['dir'],  # Run in temp directory
            capture_output=True,
            text=True,
            timeout=60
        )
        output_str += compile_result.stdout + compile_result.stderr
    except Exception as e:
        output_str += f"Compile error: {str(e)}\n"
    
    # Simulation phase
    try:
        sim_result = run_in_memory_limited_cgroup(
            ['./' + base_name],
            cwd=tmp_env['dir'],
            capture_output=True,
            text=True,
            timeout=60
        )
        output_str += sim_result.stdout + sim_result.stderr
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout or ''  # Use empty string if None
        stderr = e.stderr or ''  # Use empty string if None
        output_str += f"{stdout}{stderr}TIMEOUT\n"
        # with open('timeouts.txt', 'a+') as f:
        #     print(f"{base_name}\n--------------------------------\n", file=f)
    except Exception as e:
        output_str += f"Simulation error: {str(e)}\n"
    
    return output_str

def analyze_verilog_run( compile_log ) -> float:
    # global format_reward
    # process compile log
    passfail = '?'
  
    error_C     = False
    error_p     = False
    error_T     = False
    num_mismatch = None
    samples = None
      
    mismatch_pattern = r'^Mismatches: (\d+) in (\d+) samples$'
    lines = compile_log.splitlines()

    for line in lines:
        if "syntax error" in line:
            passfail = 'S'
            break

        if "error" in line:
            error_C = True

        if "error: This assignment requires an explicit cast" in line:
          passfail = 'e'
          break

        if "error: Sized numeric constant must have a size greater than zero" in line:
          passfail = '0'
          break

        if "warning: always_comb process has no sensitivities" in line:
          passfail = 'n'
          break

        if "found no sensitivities so it will never trigger" in line:
          passfail = 'n'
          break

        if "is declared here as wire" in line:
          passfail = 'w'
          break

        if "Unknown module type" in line:
          passfail = 'm'
          break

        if "Unable to bind wire/reg" in line:
          error_p = True

        if "Unable to bind wire/reg/memory `clk'" in line:
          passfail = 'c'
          break

        if "TIMEOUT" in line:
          # passfail = 'T
          # break
          error_T = True

        match = re.match( mismatch_pattern, line )
        if match:
          num_mismatch = int(match.group(1))
          samples = int(match.group(2))

    if passfail == '?' and error_p:
        passfail = 'p'

    if passfail == '?' and error_C:
        passfail = 'C'

    if passfail == '?' and error_T:
        passfail = 'T'

    if passfail != '?' or num_mismatch is None:
        # if format_reward:
        #     return 0.00001
        # else:
        return 0
        # return 0.25
    elif num_mismatch > 0:
        # if format_reward:
        #     return ((samples-num_mismatch)/float(samples))*.01
        # else:
        return 0
        # return 0.3
    else:
        return 1.0  

eqy_template = """[gold]
read_verilog -sv {ref_path}
prep -top {base_name}
memory_map

[gate]
read_verilog -sv {gen_path}
prep -top {base_name}
memory_map

[strategy default]
use sby
depth 5
engine smtbmc bitwuzla
timeout 90
"""

@contextmanager
def eqy_test_env(base_name, generated_code, ref_code):
    """
    Context manager to create temporary files for a single test run.
    Automatically cleans up after use.
    """
    
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        # Create file paths in temporary directory
        gen_path = os.path.join(tmpdir, f"{base_name}_generated.sv")
        ref_path = os.path.join(tmpdir, f"{base_name}_ref.sv")
        config_path = os.path.join(tmpdir, f"{base_name}.eqy")
        
        # Write code strings to temporary files
        with open(gen_path, 'w') as f:
            f.write(generated_code)
        with open(ref_path, 'w') as f:
            f.write(ref_code)
        with open(config_path, 'w') as f:
            f.write(eqy_template.format(ref_path=ref_path, gen_path=gen_path, base_name=base_name))

        # Yield the temporary directory and file paths
        yield {
            'dir': tmpdir,
            'gen': gen_path,
            'ref': ref_path,
            'config': config_path,
        }

def run_eqy_test(base_name, tmp_env):
    """
    Run Yosys EQY in a temporary environment and capture outputs.
    """
    output_str = f"Testing {base_name} with Yosys EQY\n"
    gen, ref, config = tmp_env['gen'], tmp_env['ref'], tmp_env['config']
    
    # run eqy
    run_cmd = ['eqy', config]
            #    'systemd-run',
            #    '--user',
            #    '--scope',
            #    '--collect',
            #    "--property=KillMode=control-group",
            #    "--property=SendSIGHUP=yes",
            #    '-p', 'MemoryMax=14G',

    try:
        compile_result = run_in_memory_limited_cgroup(
            run_cmd,
            cwd=tmp_env['dir'],  # Run in temp directory
            capture_output=True,
            text=True,
            timeout=90
        )
        output_str += compile_result.stdout + compile_result.stderr
    except Exception as e:
        output_str += f"Error: {str(e)}\n"
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout or ''  # Use empty string if None
        stderr = e.stderr or ''  # Use empty string if None
        output_str += f"{stdout}{stderr}TIMEOUT\n"
    
    return output_str

def analyze_eqy_run( run_log ) -> float:
    if "Successfully proved designs equivalent" in run_log and "DONE (PASS, rc=0)" in run_log:
        # return 1.0
        return 1.0
    elif "Failed to prove equivalence" in run_log and "DONE" in run_log:
        return 0
        # return 0.3
    else:
        return 0
        # return 0.25

def extract_answer(text: str) -> str:
    if reasoning_mode:
        answer = text.partition("</think>")[-1]
        return answer.strip()
    else:
        return text

def extract_first_code_block(gen_text: str, tag_type: str) -> str:
    code = ""
    if tag_type == "tag1":
        #re.search(r"\[BEGIN\].*?\[DONE\]", gen_text, flags=re.S|re.M)
        match = re.search(r"\[BEGIN\](.*?)\[DONE\]", gen_text, flags=re.S|re.M)
        if bool(match):
            code = match.group(1)
    elif tag_type == "tag2":
        #re.search(r"\[BEGIN\].*?\[DONE\]", gen_text, flags=re.S|re.M)
        match = re.search(r"<CODE>(.*?)</CODE>", gen_text, flags=re.S|re.M)
        if bool(match):
            code = match.group(1)
    else:
        lines = gen_text.splitlines()
        in_code_block = False
        code_lines = []
        for line in lines:
            if not in_code_block:
                if line.startswith("```"):
                    in_code_block = True
            else:
                if line.strip() == "```":
                    break
                else:
                    code_lines.append(line)
        else:
            code_lines = []
        code = "\n".join(code_lines)
    return code

def gate_count(input_string):
    return input_string.count('|') + input_string.count('&') # + input_string.count('~')

# Reward functions
def format_check_func(response, tag_type) -> bool:
    """Reward function that checks if the completion has a specific format."""
    #pattern = r"^<think>\n.*?\n</think>\n.*?endmodule"
    reasoning_tags = ""
    if reasoning_mode:
        reasoning_tags = r"<think>\n[\s\S]{50,}\n</think>\n+"
    if tag_type == "normal":
        pattern = rf"^{reasoning_tags}```.*?module.*?endmodule.*?\n.*?```" # (?:systemverilog|verilog)\n
    elif tag_type == "tag1":
        pattern = rf"^{reasoning_tags}\[BEGIN\]\n.*?module.*?endmodule.*?\n.*?\[DONE\]"
    elif tag_type == "tag2":
        pattern = rf"^{reasoning_tags}<CODE>\n.*?module.*?endmodule.*?\n.*?</CODE>"
    else:
        pattern = rf"^{reasoning_tags}.*?```.*?module.*?endmodule.*?\n.*?```" # (?:systemverilog|verilog)\n
    return re.match(pattern, response, re.S)

def format_reward_func(response, tag_type) -> float:
    reward = 0.0
    if reasoning_mode:
        if bool(re.search(r"<think>.*?</think>", response, re.S)):
            reward = reward + 0.05
        elif any(re.search(tag, response) for tag in [r"<think>", r"</think>"]):
            reward = reward + 0.02
    if tag_type == "tag1":
        if bool(re.search(r"\[BEGIN\].*?\[DONE\]", response, re.S)):
            reward = reward + 0.05
        elif any(re.search(tag, response) for tag in [r"\[BEGIN\]", r"\[DONE\]"]):
            reward = reward + 0.02
    elif tag_type == "tag2":
        if bool(re.search(r"<CODE>.*?</CODE>", response, re.S)):
            reward = reward + 0.05
        elif any(re.search(tag, response) for tag in [r"<CODE>", r"</CODE>"]):
            reward = reward + 0.02
    else:
        if bool(re.search(r"```(?:systemverilog|verilog).*?```", response, re.S)):
            reward = reward + 0.05
        elif any(re.search(tag, response) for tag in [r"```"]):
            reward = reward + 0.02
    return reward

def check_bool(completion, problem_type, solution) -> bool:
    sim_test = True
    if problem_type == "pos" or problem_type == "sop":
        pattern = r"assign out = (.*?);"
        match = re.search(pattern, completion)
        if bool(match):
            sol_match = re.search(pattern, solution)
            if gate_count(match.group(1)) == gate_count(sol_match.group(1)):
                sim_test = True
            else:
                sim_test = False
        else:
            sim_test = False
    elif problem_type == "lut":
        pattern = r"case.*?endcase"
        sim_test = bool(re.search(pattern, completion, re.S))
    elif problem_type == "term":
        pattern_sop = r"assign out_sop = (.*?);"
        pattern_pos = r"assign out_pos = (.*?);"
        match_sop = re.search(pattern_sop, completion)
        match_pos = re.search(pattern_pos, completion)
        if bool(match_sop) and bool(match_pos):
            sol_match_sop = re.search(pattern_sop, solution)
            sol_match_pos = re.search(pattern_pos, solution)
            if gate_count(match_sop.group(1)) == gate_count(sol_match_sop.group(1)) and gate_count(match_pos.group(1)) == gate_count(sol_match_pos.group(1)):
                sim_test = True
            else:
                sim_test = False
        else:
            sim_test = False
    return sim_test

file_lock = threading.Lock()

def multiproc_eval(problem_id, responses, extracted_code, test, ref, solution, problem_type, tag_type):
    if not format_check_func(responses, tag_type):
        with file_lock:
            with open('formatfails.txt', 'a+') as f:
                print(f"========== {problem_id} generation", file=f)
                print(responses, file=f)
                print(f"---------- tag_type: {tag_type}", file=f)
                print("---------- extraction", file=f)
                print(extracted_code, file=f)
                print("==========", file=f)
        return 0, "f"
        # return format_reward_func(responses, tag_type), "f"

    # Compilable code can come back with a 0.5 score because the code block label was wrong, primarily an issue where tag_type 'none' is provided 
    # code_block_deduction = 0.0
    # if (tag_type == "none" or tag_type == "normal") and not bool(re.search(r"```(?:systemverilog|verilog).*?```", responses, re.S)):
    #     code_block_deduction = 0.15

    if problem_type == "eqy":
        base_name = problem_id.rsplit('_', 1)[0]
        with eqy_test_env(base_name, extracted_code, ref) as tmp_env:
            # Run the test in the temporary environment
            result = run_eqy_test(base_name, tmp_env)
            # return analyze_eqy_run(result)-code_block_deduction, "e"
            return analyze_eqy_run(result), "e"
    else:
        # check that boolean solutions are 'minimal' by gate count
        minimal = True
        if problem_type != "vlog": # and not check_bool(extracted_code, problem_type, solution):
            minimal = check_bool(extracted_code, problem_type, solution)
            # return 10.0, "t"

        # Derive base name (e.g., from test filename or index)
        # base_name = f"{problem_id}_{idx}"  # Customize as needed
        base_name = problem_id.replace("/", "-") #base64 fix
        with temp_test_env(base_name, extracted_code, test, ref) as tmp_env:
            # Run the test in the temporary environment
            result = run_iverilog_test(base_name, tmp_env)
            score = analyze_verilog_run(result)
            if minimal:
                # return score-code_block_deduction, "s"
                return score, "s"
            # issue reward to booleans even answer is correct but representation is not minimal
            elif score > 0.9:
                # with open('bool_nonmin.txt', 'a+') as f:
                #     print(f"========== {problem_id} generation", file=f)
                #     print(extracted_code, file=f)
                #     print("---------- solution", file=f)
                #     print(solution, file=f)
                #     print("==========", file=f)
                # return 0.7-code_block_deduction, "m"
                return 0, "m"
            else:
                # return score-code_block_deduction, "t"
                return 0, "t"

def compute_score(data_source, solution_str, ground_truth, extra_info) -> float:
    extracted_answer = extract_answer(solution_str)
    extracted_code = extract_first_code_block(extracted_answer, extra_info['tag_type'])

    # f"\nPrompt:\n{prompts[0]}", 
    # with open('gendump.txt', 'a+') as f:
    #     print('-'*20, f"Question:\n{extra_info['problem_id']}", f"\nAnswer:\n{ground_truth}", f"\nResponse:\n{solution_str}", f"\nExtracted:\n{extracted_code}", file=f)
    # f.close
    
    score, failure_type = multiproc_eval(extra_info['problem_id'], solution_str, extracted_code, extra_info['test'], ground_truth, extra_info['solution'], extra_info['problem_type'], extra_info['tag_type'])
 
    with open('scores.txt', 'a+') as f:
        print(f"{extra_info['problem_id']}\t{score}, {failure_type}", file=f)
    f.close
    return score
