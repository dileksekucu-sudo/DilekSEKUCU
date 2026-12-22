import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in ("script", "style", "noscript"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "noscript") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag.lower() in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def get_text(self) -> str:
        text = html.unescape("".join(self._chunks))
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text)
        return text.strip()


class FihristParser(HTMLParser):
    def __init__(self, date_str: str) -> None:
        super().__init__()
        self.date_str = date_str
        self.items: list[dict[str, str]] = []
        self._in_item = False
        self._item_depth = 0
        self._in_link = False
        self._current_href = ""
        self._link_chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "div" and not self._in_item:
            classes = attr_map.get("class", "").split()
            if "fihrist-item" in classes:
                self._in_item = True
                self._item_depth = 1
                return
        if self._in_item:
            if tag.lower() == "div":
                self._item_depth += 1
            elif tag.lower() == "a" and not self._in_link:
                href = attr_map.get("href", "").strip()
                if href:
                    self._in_link = True
                    self._current_href = href
                    self._link_chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_item and self._in_link:
            self._link_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if not self._in_item:
            return
        if tag.lower() == "a" and self._in_link:
            title = html.unescape("".join(self._link_chunks))
            title = re.sub(r"\s+", " ", title).strip()
            title = re.sub(r"^[–—\-]+\s*", "", title).strip()
            href = urllib.parse.urljoin("https://www.resmigazete.gov.tr", self._current_href)
            if title and href:
                self.items.append(
                    {
                        "title": title,
                        "url": href,
                        "date": self.date_str,
                        "source": "Resmî Gazete",
                        "summary": "",
                    }
                )
            self._in_link = False
            self._current_href = ""
            self._link_chunks = []
        elif tag.lower() == "div":
            self._item_depth -= 1
            if self._item_depth <= 0:
                self._in_item = False
                self._item_depth = 0


def turkey_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))


def fetch_bytes(
    url: str,
    timeout: int = 30,
    retries: int = 2,
    headers: dict[str, str] | None = None,
    method: str = "GET",
    body: bytes | None = None,
    retry_delay: float = 2.0,
) -> bytes:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(retry_delay)
    raise RuntimeError(f"{type(last_exc).__name__}: {last_exc}")


def decode_html(raw: bytes, url: str) -> str:
    parsed_path = urllib.parse.urlparse(url).path.lower()
    if "resmigazete.gov.tr" in url.lower() and "/eskiler/" in parsed_path:
        return raw.decode("windows-1254", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("windows-1254", errors="replace")


def read_lines_file(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes: bytes, source_name: str, limit: int, default_date: str) -> list[dict[str, str]]:
    root = ET.fromstring(xml_bytes)
    items: list[dict[str, str]] = []

    channel_items = root.findall(".//item")
    if channel_items:
        for node in channel_items[:limit]:
            title = (node.findtext("title") or "").strip()
            link = (node.findtext("link") or "").strip()
            pub_date = (node.findtext("pubDate") or default_date).strip()
            desc_raw = node.findtext("description") or ""
            desc = html.unescape(re.sub(r"<[^>]+>", " ", desc_raw))
            desc = re.sub(r"\s+", " ", desc).strip()[:200]
            if title and link:
                items.append(
                    {
                        "title": re.sub(r"\s+", " ", title),
                        "url": link,
                        "date": pub_date,
                        "source": source_name,
                        "summary": desc,
                    }
                )
        return items

    ns = {"atom": "http://www.w3.org/2005/Atom"}
    entries = root.findall(".//atom:entry", ns) or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for node in entries[:limit]:
        title = (node.findtext("atom:title", namespaces=ns) or node.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        link_el = node.find("atom:link", ns) or node.find("{http://www.w3.org/2005/Atom}link")
        link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
        updated = (
            node.findtext("atom:updated", namespaces=ns)
            or node.findtext("{http://www.w3.org/2005/Atom}updated")
            or default_date
        ).strip()
        summary_raw = (
            node.findtext("atom:summary", namespaces=ns)
            or node.findtext("{http://www.w3.org/2005/Atom}summary")
            or ""
        )
        summary = html.unescape(re.sub(r"<[^>]+>", " ", summary_raw))
        summary = re.sub(r"\s+", " ", summary).strip()[:200]
        if title and link:
            items.append(
                {
                    "title": re.sub(r"\s+", " ", title),
                    "url": link,
                    "date": updated,
                    "source": source_name,
                    "summary": summary,
                }
            )
    return items


def fetch_seen_urls(repo: str, token: str) -> set[str]:
    seen: set[str] = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    raw = fetch_bytes(url, timeout=30, retries=2, headers=headers)
    issues = json.loads(raw.decode("utf-8", errors="replace"))
    url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
    for issue in issues:
        body = issue.get("body") or ""
        for match in url_pattern.findall(body):
            cleaned = match.rstrip(".,;:")
            seen.add(cleaned)
    return seen


def extract_json_array(text: str) -> list[dict]:
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı.")
    depth = 0
    in_string = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    candidate = text[start : idx + 1]
                    parsed = json.loads(candidate)
                    if not isinstance(parsed, list):
                        raise ValueError("JSON kökü dizi değil.")
                    return parsed
    raise ValueError("Kapanmayan JSON dizisi.")


def call_gemini_single_model(model: str, api_key: str, prompt: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            raw = fetch_bytes(
                url,
                timeout=180,
                retries=0,
                headers=headers,
                method="POST",
                body=body,
            )
            data = json.loads(raw.decode("utf-8", errors="replace"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates yanıtı.")
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
            combined = "".join(texts).strip()
            if not combined:
                raise RuntimeError("Boş metin yanıtı.")
            return combined
        except Exception as exc:
            last_exc = exc
            if attempt < 2:
                print(f"Gemini hata ({model}), 20 sn bekleniyor...", flush=True)
                time.sleep(20)
    raise RuntimeError(f"{model}: {last_exc}")


def call_gemini(primary_model: str, fallback_model: str, api_key: str, prompt: str) -> tuple[str, str]:
    try:
        text = call_gemini_single_model(primary_model, api_key, prompt)
        return text, primary_model
    except Exception as primary_exc:
        print(f"Birincil model başarısız, yedek model deneniyor ({fallback_model})...", flush=True)
        try:
            text = call_gemini_single_model(fallback_model, api_key, prompt)
            return text, f"{fallback_model} (yedek; birincil hata: {primary_exc})"
        except Exception as fallback_exc:
            raise RuntimeError(
                f"Birincil ({primary_model}): {primary_exc} | Yedek ({fallback_model}): {fallback_exc}"
            )


def fetch_page_excerpt(url: str) -> str:
    raw = fetch_bytes(url, timeout=30, retries=2)
    html_text = decode_html(raw, url)
    parser = TextExtractor()
    parser.feed(html_text)
    text = parser.get_text()
    return text[:1500]


def send_email(subject: str, markdown_body: str, issue_url: str) -> str:
    address = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    app_password = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not address or not app_password:
        return "Atlandı (GMAIL_ADDRESS veya GMAIL_APP_PASSWORD tanımlı değil)."

    plain_body = f"{markdown_body}\n\nGitHub Issue: {issue_url}\n"
    html_lines: list[str] = []
    for line in markdown_body.splitlines():
        if line.startswith("### "):
            heading = html.escape(line[4:].strip())
            html_lines.append(f"<h3>{heading}</h3>")
        else:
            escaped = html.escape(line)
            escaped = re.sub(
                r"\[([^\]]+)\]\((https?://[^\s\)]+)\)",
                r'<a href="\2">\1</a>',
                escaped,
            )
            escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
            html_lines.append(f"<p>{escaped}</p>" if escaped.strip() else "<br>")
    html_lines.append(f'<p><strong>GitHub Issue:</strong> <a href="{html.escape(issue_url)}">{html.escape(issue_url)}</a></p>')
    html_body = "<html><body>" + "\n".join(html_lines) + "</body></html>"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = address
    msg["To"] = address
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
        server.login(address, app_password)
        server.send_message(msg)
    return "Gönderildi."


def create_github_issue(repo: str, token: str, owner: str, title: str, body: str) -> str:
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload: dict[str, object] = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    raw = fetch_bytes(
        url,
        timeout=30,
        retries=2,
        headers=headers,
        method="POST",
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return str(data.get("html_url") or "")


def main() -> None:
    now_tr = turkey_now()
    date_iso = now_tr.strftime("%Y-%m-%d")
    date_tr = now_tr.strftime("%d.%m.%Y")

    print("İlgi alanları okunuyor...", flush=True)
    interests = read_lines_file("ilgi_alanlari.txt")
    print(f"{len(interests)} ilgi alanı alındı", flush=True)

    source_statuses: list[str] = []
    collected: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    gh_token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    gh_owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()

    print("Önceki bülten bağlantıları kontrol ediliyor...", flush=True)
    try:
        historical_urls = fetch_seen_urls(repo, gh_token)
        print(f"{len(historical_urls)} eski bağlantı bulundu", flush=True)
    except Exception as exc:
        historical_urls = set()
        print(f"Eski issue okunamadı: {exc}", flush=True)

    def add_items(items: list[dict[str, str]], label: str) -> None:
        added = 0
        for it in items:
            url = it["url"].strip()
            if not url or url in seen_urls or url in historical_urls:
                continue
            seen_urls.add(url)
            it["summary"] = (it.get("summary") or "")[:200]
            collected.append(it)
            added += 1
        source_statuses.append(f"- {label}: {added} madde")
        print(f"{added} madde alındı ({label})", flush=True)

    # 2a) Resmî Gazete
    print("Resmî Gazete okunuyor...", flush=True)
    rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={date_iso}"
    try:
        rg_raw = fetch_bytes(rg_url, timeout=30, retries=2)
        rg_html = decode_html(rg_raw, rg_url)
        parser = FihristParser(date_iso)
        parser.feed(rg_html)
        add_items(parser.items, "Resmî Gazete")
    except Exception as exc:
        source_statuses.append(f"- Resmî Gazete: Hata ({exc})")
        print(f"Resmî Gazete hatası: {exc}", flush=True)

    # 2b) OGM RSS
    print("OGM duyuruları okunuyor...", flush=True)
    ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        ogm_raw = fetch_bytes(ogm_url, timeout=30, retries=2)
        ogm_items = parse_rss_items(ogm_raw, "OGM", 15, date_iso)
        add_items(ogm_items, "OGM RSS")
    except Exception as exc:
        source_statuses.append(f"- OGM RSS: Hata ({exc})")
        print(f"OGM RSS hatası: {exc}", flush=True)

    # 2c) Google Haberler RSS
    print("Google Haberler taranıyor...", flush=True)
    for topic in interests:
        encoded = urllib.parse.quote_plus(topic)
        gnews_url = f"https://news.google.com/rss/search?q={encoded}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        label = f"Google Haberler ({topic})"
        try:
            g_raw = fetch_bytes(gnews_url, timeout=30, retries=2)
            g_items = parse_rss_items(g_raw, "Google Haberler", 5, date_iso)
            add_items(g_items, label)
        except Exception as exc:
            source_statuses.append(f"- {label}: Hata ({exc})")
            print(f"{label} hatası: {exc}", flush=True)

    # 2d) Ek RSS kaynakları
    extra_feeds = read_lines_file("kaynaklar.txt")
    if extra_feeds:
        print("Ek RSS kaynakları okunuyor...", flush=True)
        for feed_url in extra_feeds:
            label = f"RSS ({feed_url})"
            try:
                f_raw = fetch_bytes(feed_url, timeout=30, retries=2)
                host = urllib.parse.urlparse(feed_url).netloc or feed_url
                f_items = parse_rss_items(f_raw, host, 10, date_iso)
                add_items(f_items, label)
            except Exception as exc:
                source_statuses.append(f"- {label}: Hata ({exc})")
                print(f"{label} hatası: {exc}", flush=True)

    if len(collected) > 60:
        collected = collected[:60]
    print(f"Toplam {len(collected)} benzersiz madde hazırlandı", flush=True)

    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    primary_model = (os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen").strip()
    fallback_model = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-3.8-flash").strip()

    status_block = "\n## Kaynak durumu\n" + "\n".join(source_statuses)

    if not collected:
        report_body = f"Bugün yeni madde bulunamadı.\n{status_block}"
        issue_url = create_github_issue(repo, gh_token, gh_owner, f"Günlük bülten - {date_tr}", report_body)
        email_status = send_email(f"Günlük bülten - {date_tr}", report_body, issue_url)
        print(f"E-posta durumu: {email_status}", flush=True)
        return

    # 3) Gemini ile seçim
    print("Gemini seçim yapıyor...", flush=True)
    compact_list = [
        {
            "no": idx + 1,
            "title": it["title"],
            "source": it["source"],
            "date": it["date"],
            "summary": it["summary"],
        }
        for idx, it in enumerate(collected)
    ]
    selection_prompt = (
        "Aşağıdaki ilgi alanları ve madde listesine göre seçim yap.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç; toplamda en fazla 10 madde seç.\n"
        "Listede olmayan numara uydurma. Yalnızca şu JSON formatında yanıt ver:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(compact_list, ensure_ascii=False)}"
    )

    try:
        selection_raw, used_model_sel = call_gemini(primary_model, fallback_model, api_key, selection_prompt)
        selections = extract_json_array(selection_raw)
    except Exception as exc:
        print(f"Gemini seçim hatası: {exc}", flush=True)
        preview = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']}) - {it['url']}"
            for it in collected[:20]
        )
        report_body = (
            f"Hata: {exc}\n\n"
            f"## Toplanan başlıklar (ilk 20)\n{preview}\n"
            f"{status_block}"
        )
        issue_url = create_github_issue(repo, gh_token, gh_owner, "Gemini'ye ulaşılamadı", report_body)
        email_status = send_email("Gemini'ye ulaşılamadı", report_body, issue_url)
        print(f"E-posta durumu: {email_status}", flush=True)
        return

    time.sleep(5)

    # Seçilen maddeleri topla (toplam en fazla 10, ilgi alanı başına en fazla 3)
    topic_to_indices: dict[str, list[int]] = {t: [] for t in interests}
    chosen_indices: list[int] = []
    for entry in selections:
        if not isinstance(entry, dict):
            continue
        topic = str(entry.get("ilgi_alani") or "").strip()
        nums = entry.get("maddeler") or []
        if topic not in topic_to_indices:
            topic_to_indices[topic] = []
        for n in nums:
            if not isinstance(n, int):
                continue
            idx = n - 1
            if 0 <= idx < len(collected):
                if len(topic_to_indices[topic]) < 3 and idx not in topic_to_indices[topic]:
                    if len(chosen_indices) < 10:
                        topic_to_indices[topic].append(idx)
                        if idx not in chosen_indices:
                            chosen_indices.append(idx)

    if not chosen_indices:
        report_body = f"Seçilecek uygun madde bulunamadı.\n{status_block}"
        issue_url = create_github_issue(repo, gh_token, gh_owner, f"Günlük bülten - {date_tr}", report_body)
        email_status = send_email(f"Günlük bülten - {date_tr}", report_body, issue_url)
        print(f"E-posta durumu: {email_status}", flush=True)
        return

    # 4) İçerik getirme
    print("Seçilen maddelerin içerikleri getiriliyor...", flush=True)
    excerpts: dict[int, str] = {}
    for idx in chosen_indices:
        item = collected[idx]
        try:
            excerpt = fetch_page_excerpt(item["url"])
            excerpts[idx] = excerpt if excerpt else (item["summary"] or item["title"])
        except Exception as exc:
            fallback_txt = item["summary"] or item["title"]
            excerpts[idx] = f"{fallback_txt} (Not: sayfa açılamadı: {exc})"

    # 5) Gemini ile özet
    print("Gemini bülten yazıyor...", flush=True)
    grouped_payload = []
    for topic in topic_to_indices:
        items_payload = []
        for idx in topic_to_indices[topic]:
            it = collected[idx]
            items_payload.append(
                {
                    "title": it["title"],
                    "url": it["url"],
                    "source": it["source"],
                    "date": it["date"],
                    "short_summary": it["summary"],
                    "text": excerpts.get(idx, it["summary"] or it["title"]),
                }
            )
        grouped_payload.append({"ilgi_alani": topic, "maddeler": items_payload})

    summary_prompt = (
        "Yalnızca verilen metinlere dayan, bilgi uydurma. Başlıkları ve bağlantıları aynen koru. "
        "Yabancı dildeki haberleri Türkçe özetle.\n"
        "Şu Markdown biçiminde bir günlük bülten yaz:\n"
        "- Her ilgi alanı bir ara başlık olsun (### ...).\n"
        "- Her madde için şu yapıyı kullan:\n"
        "  *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"Veriler:\n{json.dumps(grouped_payload, ensure_ascii=False)}"
    )

    try:
        bulletin_md, used_model_sum = call_gemini(primary_model, fallback_model, api_key, summary_prompt)
    except Exception as exc:
        print(f"Gemini özet hatası: {exc}", flush=True)
        preview = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']}) - {it['url']}"
            for it in collected[:20]
        )
        report_body = (
            f"Hata: {exc}\n\n"
            f"## Toplanan başlıklar (ilk 20)\n{preview}\n"
            f"{status_block}"
        )
        issue_url = create_github_issue(repo, gh_token, gh_owner, "Gemini'ye ulaşılamadı", report_body)
        email_status = send_email("Gemini'ye ulaşılamadı", report_body, issue_url)
        print(f"E-posta durumu: {email_status}", flush=True)
        return

    model_info = f"\n- Kullanılan modeller: seçim={used_model_sel}, özet={used_model_sum}"
    final_body = f"{bulletin_md.strip()}\n{status_block}{model_info}"

    print("GitHub issue açılıyor...", flush=True)
    issue_title = f"Günlük bülten - {date_tr}"
    issue_url = create_github_issue(repo, gh_token, gh_owner, issue_title, final_body)
    print(f"Issue açıldı: {issue_url}", flush=True)

    print("E-posta gönderiliyor...", flush=True)
    email_status = send_email(issue_title, final_body, issue_url)
    print(f"E-posta durumu: {email_status}", flush=True)


if __name__ == "__main__":
    main()
