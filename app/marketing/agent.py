import json, os
try:
    from mistralai import Mistral
except ImportError:
    from mistralai.client import Mistral

MISTRAL_MODEL = os.getenv("MISTRAL_MODEL", "mistral-large-latest")
PORTAL_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8080")
LIMITS = {"vk": 15000, "ok": 6000, "facebook": 5000, "instagram": 2200,
          "reddit": 4000, "x": 280, "tiktok": 2200}

SYSTEM = (
    "Ты — маркетинговый AI-агент портала лицензий WinCut (ПО оптимизации раскроя "
    "для форматно-раскроечных станков SCM Group / Gabbiani). Пиши правдивые рекламные "
    "посты для B2B-аудитории мебельных производств. Запрещено: называть портал "
    "официальным сайтом SCM Group, обещать взлом/кряки, гарантировать результаты. "
    "Каждый пост заканчивается призывом к действию и ссылкой " + PORTAL_URL + ". "
    "Стиль: деловой, конкретный, без воды. Хэштеги: 3-6 релевантных."
)

def generate_posts(topic: str, brief: str, networks: list[str], lang: str = "ru") -> list[dict]:
    api_key = os.getenv("MISTRAL_API_KEY", "")
    if not api_key:
        raise RuntimeError("MISTRAL_API_KEY не задан в .env")
    client = Mistral(api_key=api_key)
    rules = "; ".join(f"{n}: лимит {LIMITS[n]} символов" for n in networks)
    user = (
        f"Тема кампании: {topic}\nБриф: {brief}\nЯзык: {lang}\n"
        f"Сети: {', '.join(networks)} ({rules}).\n"
        "Для reddit обязательно поле title (до 300 символов). "
        'Верни строго JSON: {"posts":[{"network":"...","title":"...",'
        '"text":"...","hashtags":["..."]}]}'
    )
    resp = client.chat.complete(
        model=MISTRAL_MODEL,
        messages=[{"role": "system", "content": SYSTEM},
                  {"role": "user", "content": user}],
        response_format={"type": "json_object"}, temperature=0.6)
    data = json.loads(resp.choices[0].message.content)
    out = []
    for p in data.get("posts", []):
        net = str(p.get("network", "")).lower()
        if net not in networks:
            continue
        out.append({"network": net,
                    "title": str(p.get("title", ""))[:300],
                    "text": str(p.get("text", "")).strip()[:LIMITS[net]],
                    "hashtags": " ".join(str(h).lstrip("#") for h in p.get("hashtags", []))[:400]})
    if not out:
        raise RuntimeError("Mistral не вернул посты для выбранных сетей")
    return out
