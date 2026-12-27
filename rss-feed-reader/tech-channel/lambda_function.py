import json
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import re
import os
import boto3
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from email.utils import parsedate_to_datetime

# --- CONFIGURATION ---
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
SNS_TOPIC_ARN = os.environ.get('SNS_TOPIC_ARN')

# Fuso horário apenas para exibição das datas/horas no e-mail
LOCAL_TZ = ZoneInfo("America/Sao_Paulo")

USER_INTERESTS = (
    "HIGHEST PRIORITY (score 75-100): Java, JVM, Spring Boot, OpenJDK, JEPs, "
    "Software Architecture, Artificial Intelligence (LLMs, AI Agents, OpenAI, Gemini, open-source AI). "
    "SECONDARY PRIORITY (score 30-74): General Software Engineering, Cloud/AWS, Backend, "
    "DevOps, Databases, Python, and broader Tech news. "
    "LOW PRIORITY (score 0-29): Off-topic, marketing fluff, or minor consumer gadgets."
)

RSS_FEEDS = [
    # --- Java & Arquitetura ---
    "https://feed.infoq.com/java/news/",
    "https://vladmihalcea.com/feed/",
    "https://martinfowler.com/feed.atom",
    "https://spring.io/blog.atom",

    # --- Java Oficial (Oracle / OpenJDK) ---
    "https://inside.java/feed.xml",
    "https://insidejava.libsyn.com/rss", # Inside Java Podcast

    # --- Inteligência Artificial ---
    "https://openai.com/news/rss.xml",
    "https://huggingface.co/blog/feed.xml",
    "https://blog.google/innovation-and-ai/technology/ai/rss/",
    "https://www.technologyreview.com/topic/artificial-intelligence/feed/",

    # --- Tecnologia em Geral ---
    "https://news.ycombinator.com/rss",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",

    # --- Brasil (PT-BR) ---
    "https://www.tabnews.com.br/recentes/rss",
    "https://tecnoblog.net/feed/"
]


# --- HELPERS ---
def parse_date(date_str):
    """Parses date and forces UTC to prevent offset-naive/aware errors."""
    if not date_str:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        try:
            clean_date = date_str.replace('Z', '+00:00')
            dt = datetime.fromisoformat(clean_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return datetime(1970, 1, 1, tzinfo=timezone.utc)

def fetch_rss_items(url):
    items = []
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/121.0.0.0'}
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            root = ET.fromstring(response.read())
            atom_ns = '{http://www.w3.org/2005/Atom}'
            entries = root.findall('.//item') + root.findall(f'.//{atom_ns}entry')

            for item in entries:
                title = (item.findtext('title') or item.findtext(f'{atom_ns}title') or "No Title").strip()

                # Logic for Atom Links (prioritizing rel="alternate") vs Standard RSS
                link = "#"
                atom_links = item.findall(f'{atom_ns}link')
                if atom_links:
                    alt_link = next((ln.get('href') for ln in atom_links if ln.get('rel') == 'alternate' and ln.get('href')), None)
                    link = alt_link or atom_links[0].get('href') or "#"
                else:
                    link = (item.findtext('link') or "#").strip()

                raw_date = (item.findtext('pubDate') or
                            item.findtext(f'{atom_ns}published') or
                            item.findtext(f'{atom_ns}updated'))

                items.append({
                    "title": title,
                    "link": link,
                    "date": parse_date(raw_date)
                })
    except Exception as e:
        print(f"Error fetching {url}: {e}")
    return items

def rank_articles_with_gemini(articles):
    titles_payload = ""
    for i, a in enumerate(articles):
        titles_payload += f"ID:{i} | {a['title']}\n"

    prompt = f"""
    Rate these tech articles from 0 to 100 based on these exact priorities:
    {USER_INTERESTS}

    Rules:
    - Java and Artificial Intelligence (AI) articles MUST be ranked at the top (highest scores).
    - All other tech topics should receive lower scores than Java/AI, ordered by general engineering relevance.

    Return ONLY a JSON object in this exact format:
    {{ "scores": [ {{ "id": 0, "score": 95 }}, {{ "id": 1, "score": 45 }} ] }}

    ARTICLES:
    {titles_payload}
    """

    model_name = "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"

    headers = {"Content-Type": "application/json"}
    payload = {"contents": [{"parts": [{"text": prompt}]}]}

    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode('utf-8'))
            raw_text = result['candidates'][0]['content']['parts'][0]['text']
            clean_text = re.sub(r"```json|```", "", raw_text).strip()
            return json.loads(clean_text).get('scores', [])
    except Exception as e:
        print(f"AI Error: {e}")
        return []

def lambda_handler(event, context):
    if not GEMINI_API_KEY or not SNS_TOPIC_ARN:
        return {'statusCode': 500, 'body': 'Missing Environment Variables'}

    # Janela deslizante: últimas 24 horas (independente do horário do cron)
    now_utc = datetime.now(timezone.utc)
    cutoff_time = now_utc - timedelta(hours=24)

    all_articles = []
    seen_links = set()

    for feed in RSS_FEEDS:
        for art in fetch_rss_items(feed):
            if art['date'] >= cutoff_time and art['link'] not in seen_links:
                seen_links.add(art['link'])
                all_articles.append(art)

    if not all_articles:
        return {'statusCode': 200, 'body': 'No articles found in the last 24h.'}

    # Rank all articles from the last 24h using Gemini
    scores = rank_articles_with_gemini(all_articles)
    score_map = {item.get('id'): item.get('score', 0) for item in scores}

    for i, art in enumerate(all_articles):
        art['score'] = score_map.get(i, 0)

    # Order by relevance (descending), using publication date as tiebreaker
    all_articles.sort(key=lambda x: (x.get('score', 0), x['date']), reverse=True)

    # Format email
    date_str = now_utc.astimezone(LOCAL_TZ).strftime('%Y-%m-%d')
    email_body = f"DAILY TECH NEWS - {date_str}\n"
    email_body += f"Window: Last 24 hours | Total articles: {len(all_articles)}\n"
    email_body += "=" * 50 + "\n\n"

    for i, art in enumerate(all_articles, 1):
        local_time = art['date'].astimezone(LOCAL_TZ).strftime('%d/%m %H:%M BRT')
        email_body += f"{i}. [{art['score']}/100] {art['title']}\n"
        email_body += f"   Published: {local_time}\n"
        email_body += f"   Link: {art['link']}\n\n"

    # Send via SNS
    try:
        sns = boto3.client('sns')
        sns.publish(
            TopicArn=SNS_TOPIC_ARN,
            Subject=f"Daily Tech News - {date_str} ({len(all_articles)} artigos)",
            Message=email_body
        )
        return {'statusCode': 200, 'body': f'Success: {len(all_articles)} ranked articles sent via SNS.'}
    except Exception as e:
        print(f"SNS Error: {e}")
        return {'statusCode': 500, 'body': f"Error: {e}"}

