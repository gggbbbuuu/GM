# -*- coding: utf-8 -*-
"""Text-to-speech services for the voice-over (branch feature/lektor, step 2): Microsoft Azure Speech and Google
Cloud Text-to-Speech, with the user's own key. Both return a WAV file (16-bit PCM, 16 kHz mono), which Kodi plays
over the video with ``xbmc.playSFX``.

No Kodi import here (tested without Kodi).
"""
import base64
from xml.sax.saxutils import escape

from .http import HttpClient, NetworkError

SAMPLE_RATE = 16000  # VoiceOver 0.5.4 (user decision): 16 kHz, a third smaller than 24 kHz, still clear
AZURE_FORMAT = "riff-16khz-16bit-mono-pcm"
# VoiceOver 0.5.3 tested MP3 and Ogg Opus: Kodi's interface sounds (playSFX) play WAV only (user's test, 0.5.4).
GOOGLE_URL = "https://texttospeech.googleapis.com/v1/"

# Locale preferred when a language is spoken in several countries (else "xx-XX", else the first one).
PREFERRED_LOCALES = {
    "en": "en-US", "pt": "pt-BR", "es": "es-ES", "zh": "zh-CN", "ar": "ar-SA", "sv": "sv-SE", "da": "da-DK",
    "nb": "nb-NO", "no": "nb-NO", "cs": "cs-CZ", "el": "el-GR", "he": "he-IL", "ja": "ja-JP", "ko": "ko-KR",
    "uk": "uk-UA", "vi": "vi-VN", "hi": "hi-IN", "fa": "fa-IR", "sr": "sr-RS", "sl": "sl-SI", "et": "et-EE",
}

# The sentence of "Test the voice", in the language of the voice (English when missing).
SAMPLES = {
    "en": "Hello. This is the voice that will read the subtitles of your videos.",
    "fr": "Bonjour. Voici la voix qui lira les sous-titres de vos vidéos.",
    "de": "Hallo. Das ist die Stimme, die die Untertitel deiner Videos vorliest.",
    "es": "Hola. Esta es la voz que leerá los subtítulos de tus vídeos.",
    "it": "Ciao. Questa è la voce che leggerà i sottotitoli dei tuoi video.",
    "pt": "Olá. Esta é a voz que vai ler as legendas dos seus vídeos.",
    "pl": "Dzień dobry. To jest lektor, który będzie czytał napisy twoich filmów.",
    "nl": "Hallo. Dit is de stem die de ondertitels van je video's zal voorlezen.",
    "ru": "Здравствуйте. Это голос, который будет читать субтитры ваших видео.",
    "uk": "Вітаю. Це голос, який читатиме субтитри ваших відео.",
    "tr": "Merhaba. Bu, videolarınızın altyazılarını okuyacak olan ses.",
    "sv": "Hej. Det här är rösten som kommer att läsa upp undertexterna i dina videor.",
    "cs": "Dobrý den. Toto je hlas, který bude číst titulky vašich videí.",
    "ro": "Bună. Aceasta este vocea care va citi subtitrările videoclipurilor tale.",
    "hu": "Szia. Ez a hang fogja felolvasni a videóid feliratait.",
    "el": "Γεια σας. Αυτή είναι η φωνή που θα διαβάζει τους υπότιτλους των βίντεό σας.",
    "ja": "こんにちは。これは動画の字幕を読み上げる声です。",
    "zh": "你好。这是为你朗读视频字幕的声音。",
    "ar": "مرحبا. هذا هو الصوت الذي سيقرأ ترجمات مقاطع الفيديو الخاصة بك.",
}


# VoiceOver 0.3.3 (user request: stay within the free allowances): characters free each month per family of voices
# (Google Cloud pricing page, December 2026: Chirp 3 HD and Neural2 1 million, WaveNet and Standard 4 million;
# Azure F0: 0.5 million neural characters). Unknown families: the smallest allowance. Google counts every
# character sent, spaces included.
FREE_CHARS = {
    ("google", "chirp"): 1000000, ("google", "neural2"): 1000000, ("google", "wavenet"): 4000000,
    ("google", "standard"): 4000000, ("azure", "neural"): 500000,
}
FREE_DEFAULT = 500000
BUDGET_SHARE = 0.98  # the voice-over stops at 98 % of the free allowance (2026-12-02, user request: was 90 %;
# the setting "Stop at" changes it)


def voice_family(service, voice):
    """"chirp", "neural2", "wavenet", "standard" (Google), "neural" (Azure), else "other"."""
    if service == "azure":
        return "neural"
    name = (voice or "").lower()
    for family in ("chirp", "neural2", "wavenet", "standard"):
        if family in name:
            return family
    return "other"


def free_chars(service, voice):
    return FREE_CHARS.get((service, voice_family(service, voice)), FREE_DEFAULT)


def budget_chars(service, voice, share=BUDGET_SHARE):
    """Characters a month the voice-over may use with this voice (``share`` of the free allowance)."""
    return int(free_chars(service, voice) * share)


# Azure regions with neural text to speech (Microsoft's "Speech service supported regions" page, December 2026), as
# offered in the settings (user request: a list instead of typing the region).
AZURE_REGIONS = (
    "westeurope",
    "northeurope",
    "francecentral",
    "germanywestcentral",
    "italynorth",
    "norwayeast",
    "swedencentral",
    "switzerlandnorth",
    "switzerlandwest",
    "uksouth",
    "ukwest",
    "eastus",
    "eastus2",
    "centralus",
    "northcentralus",
    "southcentralus",
    "westcentralus",
    "westus",
    "westus2",
    "westus3",
    "canadacentral",
    "canadaeast",
    "brazilsouth",
    "australiaeast",
    "centralindia",
    "eastasia",
    "southeastasia",
    "japaneast",
    "japanwest",
    "koreacentral",
    "uaenorth",
    "qatarcentral",
    "southafricanorth",
)


class TTSError(Exception):
    """The service refused or failed."""


class TTSBudgetError(Exception):
    """The monthly budget of free characters is used (raised by the add-on before asking the service)."""

    def __init__(self, family, used, budget, share=BUDGET_SHARE):
        Exception.__init__(self, "%s: %d of %d characters used this month" % (family, used, budget))
        self.family = family
        self.share = share
        self.used = used
        self.budget = budget


class TTSAuthError(TTSError):
    """Key missing, wrong, or not allowed (wrong region, API not enabled)."""


class TTSQuotaError(TTSError):
    """Free allowance or rate limit reached."""


class TTSRateLimit(TTSError):
    """Too many requests for now (HTTP 429): slow down, then go on (VoiceOver 0.3.2, user's log: Google answered
    429 after 30 lines in 28 s and the voice-over stopped). ``retry_after``: seconds, when the service says."""

    def __init__(self, message, retry_after=None):
        TTSError.__init__(self, message)
        self.retry_after = retry_after


class TTSUnreachable(TTSError):
    """Network problem."""


class Voice(object):
    def __init__(self, id, locale, name, gender=""):
        self.id = id
        self.locale = locale
        self.name = name
        self.gender = gender

    @property
    def label(self):
        gender = " - %s" % self.gender.lower() if self.gender else ""
        return "%s (%s%s)" % (self.name, self.locale, gender)

    def __repr__(self):
        return "Voice(%r)" % self.id


def base_language(code):
    return (code or "").split("-")[0].lower()


def preferred_locale(language):
    """"fr" -> "fr-FR", "en" -> "en-US", "pt-BR" -> "pt-BR"."""
    if "-" in (language or ""):
        lang, region = language.split("-", 1)
        return "%s-%s" % (lang.lower(), region.upper())
    lang = base_language(language)
    return PREFERRED_LOCALES.get(lang, "%s-%s" % (lang, lang.upper()))


def sample_text(language):
    return SAMPLES.get(base_language(language), SAMPLES["en"])


def voices_for(voices, language):
    """The voices of a language, the preferred country first, then by name."""
    lang = base_language(language)
    preferred = preferred_locale(language)
    found = [v for v in voices if base_language(v.locale) == lang]
    return sorted(found, key=lambda v: (v.locale != preferred, v.locale, _rank(v), v.name))


def _rank(voice):
    """Google: the natural voices first (cheaper "Standard" ones last)."""
    for i, kind in enumerate(("Neural2", "Wavenet", "Chirp")):
        if kind in voice.id:
            return i
    return 9 if "Standard" in voice.id else 5


def _check(resp, service):
    if resp.status == 200:
        return
    detail = resp.text[:200].strip()
    if resp.status in (401, 403):
        if "quota" in detail.lower():
            raise TTSQuotaError("%s: quota reached (%s)" % (service, detail))
        raise TTSAuthError("%s: key refused (HTTP %d) %s" % (service, resp.status, detail))
    if resp.status == 429:
        try:
            retry = float(resp.header("Retry-After") or 0) or None
        except (TypeError, ValueError):
            retry = None
        raise TTSRateLimit("%s: too many requests (HTTP 429) %s" % (service, detail), retry)
    raise TTSError("%s: HTTP %d %s" % (service, resp.status, detail))


class AzureSpeech(object):
    """Azure AI Speech (REST): a "Speech" resource of the Azure portal, its key and region."""
    id = "azure"
    name = "Microsoft Azure"

    def __init__(self, key, region, http=None):
        self.key = (key or "").strip()
        self.region = (region or "").strip().lower().replace(" ", "")
        self.http = http or HttpClient(timeout=20)

    def _base(self):
        if not self.key:
            raise TTSAuthError("Microsoft Azure: no key")
        if not self.region:
            raise TTSAuthError("Microsoft Azure: no region")
        return "https://%s.tts.speech.microsoft.com/cognitiveservices/" % self.region

    def voices(self):
        try:
            resp = self.http.get(self._base() + "voices/list", headers={"Ocp-Apim-Subscription-Key": self.key})
        except NetworkError as err:
            raise TTSUnreachable("Microsoft Azure: %s" % err)
        _check(resp, self.name)
        return [Voice(v.get("ShortName", ""), v.get("Locale", ""), v.get("LocalName") or v.get("DisplayName", ""),
                      v.get("Gender", "")) for v in resp.json()]

    def synthesize(self, text, voice, rate=1.0):
        locale = "-".join(voice.split("-")[:2])
        percent = int(round((rate - 1.0) * 100))
        ssml = ("<speak version='1.0' xml:lang='%s'><voice name='%s'><prosody rate='%+d%%'>%s</prosody></voice>"
                "</speak>" % (locale, escape(voice, {"'": "&apos;"}), percent, escape(text)))
        headers = {"Ocp-Apim-Subscription-Key": self.key, "Content-Type": "application/ssml+xml",
                   "X-Microsoft-OutputFormat": AZURE_FORMAT, "Accept": "audio/wav"}
        try:
            resp = self.http.post(self._base() + "v1", data=ssml.encode("utf-8"), headers=headers)
        except NetworkError as err:
            raise TTSUnreachable("Microsoft Azure: %s" % err)
        _check(resp, self.name)
        return resp.body


class GoogleSpeech(object):
    """Google Cloud Text-to-Speech: an API key of a project where the API is enabled."""
    id = "google"
    name = "Google Cloud"

    def __init__(self, key, http=None):
        self.key = (key or "").strip()
        self.http = http or HttpClient(timeout=20)

    def _params(self, **extra):
        if not self.key:
            raise TTSAuthError("Google Cloud: no key")
        extra["key"] = self.key
        return extra

    def voices(self):
        try:
            resp = self.http.get(GOOGLE_URL + "voices", params=self._params())
        except NetworkError as err:
            raise TTSUnreachable("Google Cloud: %s" % err)
        _check(resp, self.name)
        found = []
        for v in resp.json().get("voices", []):
            for locale in v.get("languageCodes", [])[:1]:
                name = v.get("name", "")
                found.append(Voice(name, locale, name, v.get("ssmlGender", "")))
        return found

    def synthesize(self, text, voice, rate=1.0):
        audio = {"audioEncoding": "LINEAR16", "sampleRateHertz": SAMPLE_RATE, "speakingRate": round(rate, 2)}
        body = {"input": {"text": text},
                "voice": {"languageCode": "-".join(voice.split("-")[:2]), "name": voice},
                "audioConfig": audio}
        try:
            resp = self.http.post(GOOGLE_URL + "text:synthesize", params=self._params(), json_body=body)
        except NetworkError as err:
            raise TTSUnreachable("Google Cloud: %s" % err)
        _check(resp, self.name)
        return base64.b64decode(resp.json().get("audioContent", ""))  # LINEAR16: a WAV file, header included


def create(service, azure_key="", azure_region="", google_key="", http=None):
    if service == "google":
        return GoogleSpeech(google_key, http=http)
    return AzureSpeech(azure_key, azure_region, http=http)
