# AI-Driven DevOps Stack Starter

A plug-and-play starter pack for building **autonomous DevOps pipelines** — from monitoring to AI-powered optimization.

This stack combines **Prometheus**, **Haystack**, and **agentic AI** (via OpenAI) to create a self-aware, self-healing system that observes, reasons, and acts — all with human-defined policies.

---

## What It Does

- Collects real-time infrastructure metrics with **Prometheus**  
- Interprets context using **Haystack** reasoning API  
- Uses **LLM agents** to detect anomalies and propose fixes  
- Automatically executes scaling or recovery actions (with policy guardrails)  
- Notifies engineers via **Slack** and/or email  
- Generates summaries and runbook updates using **Generative AI**

---

## Quick Start

### Prerequisites
- Docker and Docker Compose installed
- OpenAI API key
- (Optional) Slack webhook URL for notifications
- (Optional) Gmail credentials for email notifications

### Setup Instructions

**1. Clone and Navigate**

```bash
git clone git@github.com:daviskoko/ai-devops-stacks.git
```

```bash
cd ai-devops-stacks
```

**2. Configure Environment**

```bash
cp .env.example .env
```
To use Gemini, just set `AI_PROVIDER=gemini` and `GEMINI_API_KEY=your_key` in your `.env` file!

Edit .env with your credentials

#### 3. Lauch the stack**
```bash
docker-compose up -d --build
```

#### 4. Verify Services**

#### Open these URLs in your browser:
- Prometheus Dashboard: http://localhost:9090
- Haystack API: http://localhost:8000/metrics/context
- Check cAdvisor metrics: http://localhost:8080
- Check Node Exporter metrics: http://localhost:9100/metrics
- Access Grafana: http://localhost:3000
- Agent Logs: ```docker-compose logs -f agent```

### What Happens Next?
- The AI agent starts monitoring every 30 seconds
- Prometheus collects container metrics
- Haystack provides contextual analysis
- The agent makes scaling decisions based on CPU usage
- Notifications are sent to your configured channels

---

### Troubleshooting
- **Agent not starting?** Check your OpenAI API key in `.env`
- **Module import errors?** Restart the containers: `docker-compose down && docker-compose up -d --build`
- **No metrics?** Ensure Docker containers are running: `docker ps`
- **Notifications failing?** Verify Slack/email credentials in `.env`
- **Check logs**: `docker-compose logs -f agent` for detailed error messages

---

## Link to article
- LinkedIn: https://www.linkedin.com/pulse/my-new-ai-devops-stack-from-monitoring-autonomous-godswill-koko-jpdrf

---

## Architecture Overview

┌──────────────────────────┐
│ Prometheus │
│ Collects metrics from │
│ containers & hosts │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ Haystack │
│ Contextualizes metrics │
│ (CPU, memory, latency) │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ AI Agent (LLM) │
│ Analyzes + Decides │
│ Executes scale/recover │
│ Updates runbooks │
└─────────────┬────────────┘
│
▼
┌──────────────────────────┐
│ Notifications Layer │
│ Slack / Email / Logs │
└──────────────────────────┘
