class SocialNotConfigured(RuntimeError):
    pass

class SocialAdapter:
    platform = "unknown"
    def publish(self, text: str, target: str) -> dict:
        raise SocialNotConfigured(
            f"{self.platform}: официальный API-адаптер требует настройки OAuth, "
            "разрешений и проверки актуального API. Публикация не выполнялась."
        )
