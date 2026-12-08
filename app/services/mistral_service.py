import os
from mistralai import Mistral

def generate_advertising_text(product_facts: str, platform: str) -> str:
    key = os.getenv("MISTRAL_API_KEY", "").strip()
    if not key:
        raise RuntimeError("MISTRAL_API_KEY is not configured")
    client = Mistral(api_key=key)
    model = os.getenv("MISTRAL_MODEL", "mistral-small-latest")
    response = client.chat.complete(
        model=model,
        messages=[
            {"role": "system", "content": (
                "Создавай точный рекламный черновик на русском языке. "
                "Не выдумывай свойства, цены, гарантии, официальную аффилиацию "
                "или доступность лицензий. Не обещай то, чего нет в исходных фактах."
            )},
            {"role": "user", "content": f"Площадка: {platform}\\nПодтверждённые факты:\\n{product_facts}"}
        ],
        temperature=0.4,
    )
    return response.choices[0].message.content
