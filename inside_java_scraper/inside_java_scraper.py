import urllib.request
import urllib.error
import re
import html
import os
import boto3
import subprocess
from datetime import datetime, timezone, timedelta

SNS_TOPIC_ARN = os.environ.get("SNS_TOPIC_ARN")
AWS_REGION = os.environ.get("AWS_REGION", "us-east-2")

# Quantos dias para trás você quer buscar (ex: 180 dias = ~6 meses)
DAYS_BACK = 180
CUTOFF_DATE = datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)

# Arquivo de saída no Linux
OUTPUT_FILE = "/tmp/inside_java_historico.txt"

BASE_URL = "https://inside.java"
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/121.0.0.0'}

# Regex capturando cada bloco de título + byline (ignorando os hashes das classes CSS)
POST_PATTERN = re.compile(
    r'<h2 class="PostHeaderItem-[^"]*-title">\s*'
    r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>'
    r'.*?'
    r'<span class="Byline-[^"]*-byline">(.*?)</span>',
    flags=re.S | re.I
)

# Extrai a data no formato "on December 26, 2026"
DATE_PATTERN = re.compile(r'\bon\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\b')

# Extrai o link da próxima página do paginador (ex: /page2/)
NEXT_PAGE_PATTERN = re.compile(r'<a[^>]+id="Paginator-[^"]*-next"[^>]+href=["\']([^"\']+)["\']', flags=re.I)


def fetch_url(url):
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def parse_posts(page_html):
    posts = []
    for match in POST_PATTERN.finditer(page_html):
        href = html.unescape(match.group(1).strip())
        if href.startswith('/'):
            href = BASE_URL + href

        title = html.unescape(re.sub(r'<[^>]+>', '', match.group(2))).strip()
        byline_raw = html.unescape(re.sub(r'<[^>]+>', '', match.group(3))).strip()

        pub_date = None
        m_date = DATE_PATTERN.search(byline_raw)
        if m_date:
            try:
                pub_date = datetime.strptime(m_date.group(1), '%B %d, %Y').replace(tzinfo=timezone.utc)
            except ValueError:
                pass

        posts.append({
            "title": title,
            "link": href,
            "date": pub_date
        })
    return posts

def send_via_sns(subject, message):
    encoded = message.encode("utf-8")
    if len(encoded) > 250_000:
        message = encoded[:250_000].decode("utf-8", errors="ignore") + "\n\n[...Truncado pelo limite de 256 KB do SNS]"

    sns = boto3.client("sns", region_name=AWS_REGION)
    response = sns.publish(
        TopicArn=SNS_TOPIC_ARN,
        Subject=subject[:100],
        Message=message
    )
    print(f"E-mail enviado via SNS! MessageId: {response['MessageId']}")

def main():
    all_posts = []
    seen_links = set()
    next_url = f"{BASE_URL}/"
    page = 1

    while next_url:
        print(f"Lendo página {page}: {next_url}")
        page_html = fetch_url(next_url)
        if not page_html:
            print("Página não encontrada (404). Fim da paginação.")
            break

        posts = parse_posts(page_html)
        if not posts:
            print("Nenhum post encontrado nesta página. Parando.")
            break

        reached_cutoff = False
        for post in posts:
            if post['date'] and post['date'] < CUTOFF_DATE:
                reached_cutoff = True
                continue
            if post['link'] not in seen_links:
                seen_links.add(post['link'])
                all_posts.append(post)

        if reached_cutoff:
            print(f"Atingiu o limite de {DAYS_BACK} dias na página {page}. Parando!")
            break

        # Segue o botão "→" (Next) da própria página
        m_next = NEXT_PAGE_PATTERN.search(page_html)
        if m_next:
            href = m_next.group(1).strip()
            next_url = BASE_URL + href if href.startswith('/') else href
            page += 1
        else:
            print("Não há link para a próxima página. Fim!")
            break

    # Garante que o diretório existe e salva o arquivo em UTF-8
    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(f"INSIDE.JAVA - Últimos {DAYS_BACK} dias\n")
        f.write(f"Gerado em: {datetime.now().strftime('%d/%m/%Y %H:%M')}\n")
        f.write(f"Total encontrado: {len(all_posts)} posts\n")
        f.write("=" * 60 + "\n\n")

        for i, p in enumerate(all_posts, 1):
            d = p['date'].strftime('%d/%m/%Y') if p['date'] else 'sem data'
            f.write(f"{i}. [{d}] {p['title']}\n")
            f.write(f"   {p['link']}\n\n")

    print(f"\nConcluído! {len(all_posts)} posts salvos em: {OUTPUT_FILE}\n")
    
    if all_posts:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            report_text = f.read()
        subject = f"Inside.java Histórico ({DAYS_BACK}d) - {len(all_posts)} posts"
        send_via_sns(subject, report_text)


    # Executa cat no arquivo gerado para exibir o conteúdo no terminal
    subprocess.run(["cat", OUTPUT_FILE], check=False)


if __name__ == "__main__":
    main()
