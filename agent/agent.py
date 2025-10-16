
import sys
import os
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from notifier.slack_notifier import send_slack_message
from executor import execute_action
import time, requests

# Environment variables
PROMETHEUS_API = os.getenv("PROMETHEUS_API")
HAYSTACK_API = os.getenv("HAYSTACK_API")
AI_PROVIDER = os.getenv("AI_PROVIDER", "openai").lower()

# Initialize AI client based on provider
if AI_PROVIDER == "gemini":
    import google.generativeai as genai
    genai.configure(api_key=os.getenv("GEMINI_API_KEY"))
    ai_model = genai.GenerativeModel('gemini-pro')
elif AI_PROVIDER == "openai":
    from openai import OpenAI
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
else:
    raise ValueError(f"Unsupported AI provider: {AI_PROVIDER}")

def get_metrics():
    res = requests.get(f"{HAYSTACK_API}/metrics/context").json()
    return res

def analyze(metrics):
    prompt = f"""
    Given these metrics: {metrics}, determine if scaling or alerting is required.
    Respond with 'scale up', 'scale down', or 'ok'.
    """
    
    if AI_PROVIDER == "gemini":
        response = ai_model.generate_content(prompt)
        return response.text.strip().lower()
    elif AI_PROVIDER == "openai":
        completion = client.chat.completions.create(
            model="gpt-4o",
            messages=[{"role": "user", "content": prompt}]
        )
        return completion.choices[0].message.content.strip().lower()

def main():
    print(f"Starting AI agent with {AI_PROVIDER.upper()} provider...")
    while True:
        try:
            metrics = get_metrics()
            action = analyze(metrics)
            send_slack_message(f"AI Analysis ({AI_PROVIDER.upper()}): {action} | Metrics: {metrics}")
            if "scale up" in action:
                execute_action("scale_up")
            elif "scale down" in action:
                execute_action("scale_down")
        except Exception as e:
            print(f"Error in main loop: {e}")
            send_slack_message(f"AI Agent Error: {e}")
        time.sleep(30)

if __name__ == "__main__":
    main()
