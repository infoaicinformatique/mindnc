"""Modèle de vision dédié aux images des vidéos, et désactivation propre."""

from pbkb.config import Settings
from pbkb.ingest import Processors
from pbkb.services import Services


def _svc(**kw) -> Services:
    return Services(Settings(_env_file=None, **kw))


def test_modele_dedie_aux_videos():
    svc = _svc(vlm_model="qwen-27b", vlm_uses="ocr", video_vlm_model="qwen3-vl-8b")
    assert svc.video_vision_enabled()
    assert svc.video_vlm.model == "qwen3-vl-8b" and svc.vlm.model == "qwen-27b"
    assert svc.video_vlm.base == svc.vlm.base  # même serveur par défaut
    assert svc.video_vlm.max_tokens == 1500


def test_sans_modele_dedie_le_modele_general_sert_si_videos_demandees():
    svc = _svc(vlm_model="qwen-27b", vlm_uses="ocr,videos")
    assert svc.video_vision_enabled() and svc.video_vlm is svc.vlm
    assert not _svc(vlm_model="qwen-27b", vlm_uses="ocr").video_vision_enabled()
    assert not _svc(vlm_model="", vlm_uses="ocr,videos").video_vision_enabled()


def test_videos_desactivees_ne_retombent_pas_sur_la_vision_des_plans():
    plans = lambda png, p: "plan"  # noqa: E731
    assert Processors(vision=plans, videos=False)._video_vision is None
    assert Processors(vision=plans)._video_vision is plans  # comportement historique
    assert Processors(vision=plans, videos=False).caps("media") == ""


def test_describe_image_respecte_le_budget():
    import httpx

    from pbkb.models import OpenAICompat

    seen = {}

    def handler(req):
        import json

        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "un tableau électrique"},
                                                      "finish_reason": "stop"}]})

    m = OpenAICompat("http://x/v1", "k", "vl", client=httpx.Client(transport=httpx.MockTransport(handler)),
                     max_tokens=1500)
    assert m.describe_image(b"png", "décris") == "un tableau électrique" and seen["max_tokens"] == 1500
