from dataclasses import dataclass

from .models import Provider


@dataclass(frozen=True)
class ModeDefinition:
    key: str
    provider: Provider
    label: str
    required_checks: tuple[str, ...]
    partial_checks: tuple[str, ...] = ()
    probe_url: str = ""
    maintenance_checks: tuple[str, ...] = ()

    @property
    def probe_check(self) -> str:
        return f"{self.key} functional check"


@dataclass(frozen=True)
class ModeHealth:
    definition: ModeDefinition
    status: str
    detail: str


MODE_DEFINITIONS = (
    ModeDefinition(
        "youtube_video_audio",
        Provider.YOUTUBE,
        "Videos and audio",
        ("YouTube adapter", "yt-dlp", "youtube_video_audio functional check"),
        ("yt-dlp-ejs", "JS runtime", "ffmpeg", "ffprobe", "YouTube network"),
        "https://www.youtube.com/watch?v=QDia3e12czc",
        ("yt-dlp update",),
    ),
    ModeDefinition(
        "instagram_reels",
        Provider.INSTAGRAM,
        "Reels",
        ("Instagram adapter", "yt-dlp", "instagram_reels functional check"),
        ("ffmpeg", "ffprobe"),
        "https://www.instagram.com/reel/Chunk8-jurw/",
        ("yt-dlp update",),
    ),
    ModeDefinition(
        "instagram_posts",
        Provider.INSTAGRAM,
        "Posts and carousels",
        ("Instagram adapter", "Instaloader", "instagram_posts functional check"),
        (),
        "https://www.instagram.com/p/DfxoTLroYRw/",
        ("Instaloader update",),
    ),
    ModeDefinition(
        "facebook_videos",
        Provider.FACEBOOK,
        "Videos and Reels",
        ("Facebook adapter", "yt-dlp", "facebook_videos functional check"),
        ("ffmpeg", "ffprobe"),
        "https://www.facebook.com/video.php?v=274175099429670",
        ("yt-dlp update",),
    ),
    ModeDefinition(
        "tiktok_videos",
        Provider.TIKTOK,
        "Videos",
        ("TikTok adapter", "yt-dlp", "curl-cffi", "tiktok_videos functional check"),
        ("ffmpeg", "ffprobe"),
        "https://www.tiktok.com/@patroxofficial/video/6742501081818877190?langCountry=en",
        ("yt-dlp update",),
    ),
)

UNSUPPORTED_MODES = (
    (Provider.INSTAGRAM, "Stories", "Requires login; not supported"),
    (Provider.FACEBOOK, "Posts and photos", "Not supported"),
    (Provider.TIKTOK, "Photo posts", "Not supported"),
)

PROVIDER_LABELS = {
    Provider.YOUTUBE: "YouTube",
    Provider.INSTAGRAM: "Instagram",
    Provider.FACEBOOK: "Facebook",
    Provider.TIKTOK: "TikTok",
}

PROVIDER_SUMMARIES = {
    Provider.YOUTUBE: "Video + audio",
    Provider.INSTAGRAM: "Reels + posts",
    Provider.FACEBOOK: "Videos + Reels",
    Provider.TIKTOK: "Videos",
}


def assess_mode_health(diagnostics) -> tuple[ModeHealth, ...]:
    checks = {result["label"]: result for result in diagnostics}
    results = []
    for definition in MODE_DEFINITIONS:
        unavailable = _check_issues(definition.required_checks, checks, failure_only=True)
        if unavailable:
            results.append(ModeHealth(definition, "fail", "; ".join(unavailable)))
            continue

        pending = _check_status(definition.required_checks, checks, "checking")
        if pending:
            results.append(ModeHealth(definition, "checking", "; ".join(pending)))
            continue

        unknown = _check_status(definition.required_checks, checks, "unknown")
        if unknown:
            results.append(ModeHealth(definition, "unknown", "; ".join(unknown)))
            continue

        limitations = _check_issues(definition.required_checks, checks)
        limitations.extend(_check_issues(definition.partial_checks, checks))
        if limitations:
            results.append(ModeHealth(definition, "warn", "; ".join(limitations)))
        else:
            results.append(ModeHealth(definition, "pass", "Ready"))
    return tuple(results)


def provider_health(provider: Provider, mode_health) -> str:
    statuses = [mode.status for mode in mode_health if mode.definition.provider == provider]
    if not statuses or "checking" in statuses:
        return "checking"
    if "unknown" in statuses:
        return "unknown"
    if all(status == "fail" for status in statuses):
        return "fail"
    if any(status != "pass" for status in statuses):
        return "warn"
    return "pass"


def provider_maintenance_notices(provider: Provider, diagnostics) -> tuple[str, ...]:
    checks = {result["label"]: result for result in diagnostics}
    check_names = dict.fromkeys(
        check_name
        for definition in MODE_DEFINITIONS
        if definition.provider == provider
        for check_name in definition.maintenance_checks
    )
    notices = []
    for check_name in check_names:
        result = checks.get(check_name)
        if not result or result["status"] == "pass":
            continue
        label = check_name.removesuffix(" update")
        heading = "Update available" if result["detail"].startswith("local ") else "Update status"
        notices.append(f"{heading} — {label}: {result['detail']}")
    return tuple(notices)


def _check_issues(check_names, checks, failure_only=False):
    issues = []
    for check_name in check_names:
        result = checks.get(check_name)
        if not result:
            if not failure_only:
                issues.append(f"{check_name}: check pending")
        elif result["status"] == "fail" or (not failure_only and result["status"] == "warn"):
            issues.append(f"{check_name}: {result['detail']}")
    return issues


def _check_status(check_names, checks, status):
    issues = []
    for check_name in check_names:
        result = checks.get(check_name)
        if not result and status == "checking":
            issues.append(f"{check_name}: checking")
        elif result and result["status"] == status:
            issues.append(f"{check_name}: {result['detail']}")
    return issues
