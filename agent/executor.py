import subprocess, yaml

def load_policies():
    with open("policies.yaml") as f:
        return yaml.safe_load(f)

def execute_action(action):
    policies = load_policies()
    if action not in policies.get("allowed_actions", []):
        print(f"Action {action} not permitted by policy.")
        return
    cmd = policies["commands"].get(action)
    if cmd:
        print(f"Executing: {cmd}")
        subprocess.run(cmd, shell=True)
