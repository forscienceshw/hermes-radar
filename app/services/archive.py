import asyncio
import base64
import gzip
import html
import io
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..net import request
from ..settings import get_settings
from ..storage import atomic_write, item_directory, store_blob
from . import purge
from ..utils import clean_image_alt, now_iso, safe_name


def _meta_content(soup: BeautifulSoup, *names: str) -> str:
    for name in names:
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return ""


# ---- 原始快照读取 ----
# raw.html 可能被 gzip 压缩成 raw.html.gz 以节省空间。
# 所有读取 raw 的地方都走这几个函数，不要直接 open(raw_path)。

def raw_file(path: Path | str | None) -> Path:
    """返回实际存在的快照文件：优先原文件，其次 .gz 压缩版。"""
    p = Path(path or "")
    if p.is_file():
        return p
    gz = Path(str(p) + ".gz")
    if gz.is_file():
        return gz
    return p


def read_raw_bytes(path: Path | str | None) -> bytes:
    p = raw_file(path)
    if p.suffix.lower() == ".gz":
        with gzip.open(p, "rb") as fh:
            return fh.read()
    return p.read_bytes()


def read_raw_text(path: Path | str | None) -> str:
    """按 utf-8 容错解码，压缩与否都能读。"""
    try:
        return read_raw_bytes(path).decode("utf-8", errors="ignore")
    except OSError:
        return ""


def write_raw(folder: Path, content: bytes) -> Path:
    """原文快照落盘。

    默认 gzip：raw.html 把配图 base64 内嵌在 HTML 里，单篇 3-4 MB，压完不到
    15%，而读取侧全走 read_raw_bytes，压不压对阅读页和图片完全透明（无损）。
    设置里 storage.compress_raw 关掉时退回落原文件。
    """
    if not get_settings().get("storage", {}).get("compress_raw", True):
        return atomic_write(folder / "raw.html", content)
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=3) as fh:
        fh.write(content)
    packed = atomic_write(folder / "raw.html.gz", buf.getvalue())
    # 同一篇重新归档时清掉上一版未压缩的快照，否则 raw_file() 会优先读旧的。
    stale = folder / "raw.html"
    if stale.is_file():
        try:
            purge.unlink(stale)
        except OSError:
            pass
    return packed


def _clean_text(value: str) -> str:
    value = value.replace("\r", "\n").replace("\xa0", " ")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n\s*\n\s*\n+", "\n\n", value)
    return value.strip()


def _image_suffix(content_type: str, url: str) -> str:
    mapping = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif"}
    if content_type.split(";", 1)[0].lower() in mapping:
        return mapping[content_type.split(";", 1)[0].lower()]
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"} else ".img"


# Page furniture: QR codes, avatars, logos, "follow us" strips and ad slots.  These
# were the bulk of the 1.2 GB blob folder and none of them is worth keeping.
JUNK_ATTR_RE = re.compile(
    r"(qr|qrcode|qr_code|avatar|logo|icon|emoji|emoticon|reward|sponsor|advert|\bad\b|"
    r"banner|footer|header|profile|copyright|share_|follow|watermark|guide|badge)", re.I)
JUNK_TEXT_RE = re.compile(r"(二维码|扫码|扫一扫|关注公众号|长按识另|广告|推广|赞赏|打赏|头像|名片|公众号名片|"
                          r"在看|点赞|置顶|投稿|招聘|征稿|课程|社群)", re.I)
JUNK_URL_RE = re.compile(r"(qrcode|qr_code|/qr/|avatar|logo|/icon/|blank\.gif|pic_blank|emotion|emoji)", re.I)


def junk_image_reason(tag: Any, image_url: str) -> str:
    """Cheap, offline triage for images that are obviously not part of the article."""
    classes = tag.get("class") or []
    if isinstance(classes, str):
        classes = [classes]
    attrs = " ".join([*[str(item) for item in classes], str(tag.get("id") or ""),
                      str(tag.get("alt") or ""), str(tag.get("data-type") or "")])
    match = JUNK_ATTR_RE.search(attrs)
    if match:
        return f"页面元素（{match.group(1)}）"
    alt = str(tag.get("alt") or "")
    if alt and JUNK_TEXT_RE.search(alt):
        return "二维码或引导关注类图片"
    if JUNK_URL_RE.search(image_url):
        return "站点图标或占位图"
    try:
        width = float(str(tag.get("data-w") or 0))
    except ValueError:
        width = 0
    # WeChat records the natural width; emoji and inline icons sit far below body width.
    if 0 < width < 160:
        return f"过小的图标（宽 {int(width)}px）"
    return ""


def tiny_image_reason(data: bytes) -> str:
    """Reject spacers, emoji and blank placeholders before they reach the blob store."""
    try:
        from PIL import Image, ImageStat
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            deviation = sum(ImageStat.Stat(image.convert("RGB")).stddev) / 3
    except Exception:
        return ""
    if min(width, height) < 110:
        return f"尺寸过小（{width}×{height}）"
    if len(data) < 3500 and width * height < 60000:
        return f"近似空白图（{width}×{height}）"
    # WeChat ships full-page white placeholders when a lazy image never loads;
    # they weigh hundreds of KB each and show nothing.
    if deviation < 1.5:
        return f"纯色空白图（{width}×{height}）"
    return ""



async def _download_image(url: str, index: int, max_bytes: int) -> dict[str, Any]:
    # Measured on six articles: WeChat's `/640` path is a quality tier, not a width
    # clamp — it returns the 693-840 px bitmap the publisher uploaded, identical in
    # size to `/0`.  Asking for `/0` would only add a round trip, so take what the
    # page references.  Blurriness here comes from the upload, not from us.
    try:
        response = await request(url, max_bytes=max_bytes,
                                 headers={"Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
        content_type = response.headers.get("content-type", "")
        if content_type and not content_type.lower().startswith("image/"):
            raise ValueError(f"返回类型不是图片：{content_type}")
        reason = tiny_image_reason(response.content)
        if reason:
            # Nothing is written to disk: the blob folder is content-addressed and
            # every saved byte here used to be a spacer or an emoji.
            return {"index": index, "url": url, "skipped": reason}
        digest, path = store_blob(response.content, _image_suffix(content_type, response.url))
        return {"index": index, "url": url, "sha256": digest, "local_path": str(path),
                "relative_path": f"../../blobs/{path.parent.name}/{path.name}", "bytes": len(response.content)}
    except Exception as exc:
        return {"index": index, "url": url, "error": str(exc)}


def _image_alt(tags: list[Any]) -> str:
    """Return a usable caption carried by the <img> itself, or ''."""
    for tag in tags:
        cleaned = clean_image_alt(str(tag.get("alt") or tag.get("title") or ""))
        if cleaned:
            return cleaned
    return ""


def unstored_figure(tag: Any, index: int, url: str, reason: str) -> None:
    """把「没能存到本地」的 <img> 换成一条可点的原图地址。

    旧实现把超限的图片节点原样留在正文里：它的 src 是微信的 data: 占位，清洗时被
    删掉，最后就是一堆空 <img>——读者只看到 alt 文本，图彻底没了。宁可少存文件，
    也不能让正文出现「看不见的图」：地址还在，点一下就能回到原图，补下也能按
    data-fig 认回位置。
    """
    link = tag.new_tag("a")
    link["href"] = url
    link["data-fig"] = str(index)
    link.string = f"配图 {index + 1} 未存到本地（{reason}）· 点此打开原图"
    tag.replace_with(link)


def _sanitize(root: BeautifulSoup) -> None:
    for tag in root.select("script,style,iframe,form,input,button,noscript,svg,canvas,object,embed,meta,base,link"):
        tag.decompose()
    # The root element itself must be cleaned too: WeChat ships
    # <div id="js_content" style="visibility:hidden;opacity:0"> and the old loop
    # only visited children, so the archived reader showed a title and nothing else.
    tags = list(root.find_all(True))
    if getattr(root, "attrs", None) is not None:
        tags.insert(0, root)
    for tag in tags:
        attrs = dict(tag.attrs)
        # data-fig 是「这张图没存到本地」的占位标记，补下时靠它把图和正文位置对回去，
        # 所以它必须活过清洗（其余 class/id/style 一律丢，免得带进微信的排版垃圾）。
        for attr in attrs:
            if attr not in {"href", "src", "alt", "title", "colspan", "rowspan", "data-fig"}:
                del tag.attrs[attr]
        src = tag.get("src", "")
        if src and not src.startswith(("http://", "https://", "../../blobs/")):
            del tag.attrs["src"]
        if tag.name == "a":
            href = tag.get("href", "")
            if href and not href.startswith(("http://", "https://")):
                del tag.attrs["href"]
            else:
                tag.attrs["target"] = "_blank"
                tag.attrs["rel"] = "noopener nofollow"


def _reader_html(title: str, author: str, source_url: str, body: str, warning: str = "") -> str:
    notice = f'<div class="notice">{html.escape(warning)}</div>' if warning else ""
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{max-width:820px;margin:36px auto;padding:0 20px;font:17px/1.85 system-ui,'Microsoft YaHei',sans-serif;color:#20242a;background:#fff}}h1{{line-height:1.35;font-size:30px}}.meta{{color:#68707b;font-size:14px;border-bottom:1px solid #e5e7eb;padding-bottom:18px}}img{{max-width:100%;height:auto;cursor:zoom-in}}a{{color:#1769aa}}.notice{{background:#fff5dc;border:1px solid #edd69b;padding:12px;border-radius:8px}}pre{{white-space:pre-wrap}}#js_content,[style*="visibility"],[style*="opacity"]{{visibility:visible!important;opacity:1!important}}#imageViewer{{position:fixed;inset:0;z-index:99;background:rgba(10,16,22,.95);overflow:hidden;cursor:grab}}#imageViewer[hidden]{{display:none}}#imageViewer img{{position:absolute;transform-origin:0 0;max-width:none;max-height:none;background:#fff;box-shadow:0 12px 48px rgba(0,0,0,.55);cursor:zoom-out}}.imgdim{{font-size:12px;color:#8a929c;margin:-4px 0 14px;font-family:ui-monospace,Consolas,monospace}}#viewerHint{{position:fixed;left:0;right:0;bottom:14px;text-align:center;color:#c6d2dc;font-size:13px;pointer-events:none}}</style></head>
<body><h1>{html.escape(title)}</h1><div class="meta">{html.escape(author)} · <a href="{html.escape(source_url, quote=True)}" target="_blank" rel="noopener">原始页面</a></div>{notice}<article>{body}</article>
<div id="imageViewer" hidden><img id="viewerImg" alt=""><div id="viewerHint">双击放大 / 复位 · 滚轮缩放 · 拖动平移 · Esc 关闭</div></div>
<script>
/* 离线页会被嵌在软件工作台的 iframe 里。链接如果就地跳转，微信会回「拒绝连接」，
   而那个错误页在 iframe 里没有后退按钮——用户只能把整个阅读页关掉。所以外链一律
   交给外层（软件窗口 → 系统浏览器），页面本身永远停在本地快照。 */
(function(){{
  document.addEventListener('click',function(e){{
    var a=e.target&&e.target.closest?e.target.closest('a'):null;
    if(!a)return;
    var href=a.getAttribute('href')||'';
    if(!/^https?:/i.test(href))return;
    e.preventDefault();e.stopPropagation();
    if(window.parent&&window.parent!==window){{
      try{{window.parent.postMessage({{type:'radar:open-url',url:href}},'*');return}}catch(_){{}}
    }}
    window.open(href,'_blank','noopener');
  }},true);
}})();
</script>
<script>
(function(){{
  var box=document.getElementById('imageViewer'),im=document.getElementById('viewerImg'),hint=document.getElementById('viewerHint');
  var s=1,x=0,y=0,fit=1,drag=false,moved=false,sx=0,sy=0;
  function apply(){{im.style.transform='translate('+x+'px,'+y+'px) scale('+s+')';hint.textContent=Math.round(s*100)+'% · 双击复位 · 滚轮缩放 · 拖动平移 · Esc 关闭'}}
  function reset(){{var sw=innerWidth,sh=innerHeight,iw=im.naturalWidth||sw,ih=im.naturalHeight||sh;fit=Math.min(1,sw/iw,sh/ih)||1;s=fit;x=(sw-iw*s)/2;y=(sh-ih*s)/2;apply()}}
  function open(src,alt){{im.src=src;im.alt=alt||'';box.hidden=false;document.body.style.overflow='hidden';if(im.complete)reset();else im.onload=reset}}
  function close(){{box.hidden=true;document.body.style.overflow='';im.removeAttribute('src')}}
  function zoom(f,cx,cy){{var sw=innerWidth,sh=innerHeight;cx=(cx==null)?sw/2:cx;cy=(cy==null)?sh/2:cy;var n=Math.min(8,Math.max(.05,s*f)),r=n/s;x=cx-(cx-x)*r;y=cy-(cy-y)*r;s=n;apply()}}
  document.addEventListener('dblclick',function(e){{
    if(e.target===im){{e.preventDefault();if(s<=fit*1.02)zoom(Math.max(2,fit>0?1/fit:2),e.clientX,e.clientY);else reset();return}}
    if(e.target.tagName!=='IMG')return;e.preventDefault();open(e.target.getAttribute('src'),e.target.alt);
  }});
  box.addEventListener('wheel',function(e){{if(box.hidden)return;e.preventDefault();zoom(Math.exp(-e.deltaY*0.0015),e.clientX,e.clientY);}},{{passive:false}});
  im.addEventListener('mousedown',function(e){{drag=true;moved=false;sx=e.clientX-x;sy=e.clientY-y;e.preventDefault();}});
  window.addEventListener('mousemove',function(e){{if(!drag)return;moved=true;x=e.clientX-sx;y=e.clientY-sy;apply();}});
  window.addEventListener('mouseup',function(){{drag=false;}});
  box.addEventListener('click',function(e){{if(e.target===box&&!moved)close();}});
  document.addEventListener('keydown',function(e){{if(e.key==='Escape'&&!box.hidden)close();}});
  // Show the real pixel size under every figure.  A 674 px wide screenshot cannot
  // be made sharper by zooming; saying so beats letting it look like our compression.
  Array.prototype.forEach.call(document.querySelectorAll('article img'),function(img){{
    function tag(){{
      if(!img.naturalWidth)return;
      var nx=img.nextElementSibling;
      if(nx&&nx.className==='imgdim'){{nx.textContent=label();return;}}
      var d=document.createElement('div');d.className='imgdim';d.textContent=label();
      img.insertAdjacentElement('afterend',d);
    }}
    function label(){{
      var w=img.naturalWidth,h=img.naturalHeight;
      return '原图 '+w+'×'+h+'px'+(w<900?'（发布方就是这个尺寸，放大到超过 100% 只会变糊）':'')+' · 双击放大';
    }}
    if(img.complete)tag();else img.addEventListener('load',tag);
  }});
}})();
</script>
</body></html>"""


WECHAT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "https://mp.weixin.qq.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# Pages WeChat serves instead of the article once the publisher removes it.
GONE_MARKERS = (
    ("该内容已被发布者删除", "发布者已删除这篇推文"),
    ("此内容因违规无法查看", "内容因违规被平台屏蔽"),
    ("此内容被多人投诉", "内容被多人投诉，已无法查看"),
    ("该内容暂时无法查看", "内容暂时无法查看"),
    ("该公众号已迁移", "公众号已迁移，原链接失效"),
    ("该账号已注销", "发布账号已注销"),
    ("链接已过期", "链接已过期"),
    ("内容已删除", "内容已删除"),
)


class SourceGone(RuntimeError):
    """The publisher removed the page; whether it stays depends on the local archive."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class WechatNeedsVerification(RuntimeError):
    """微信把直接抓取挡在了人机验证页后面。

    这不是「这篇文章坏了」——多半是本机这一刻被风控限流。必须当成「稍后重试」，
    而不是把任务记成永久失败，否则一篇真文章会被永久判死。
    """

    retry_after_minutes = 45


class NotAnArticle(RuntimeError):
    """链接指向的不是文章正文（图片分享页 / 视频页 / 小程序页）。

    这类端点本身就不返回文章 HTML，重试多少次都一样，所以入口直接判定，
    不走网络、不占重试预算，并给一个准确理由。
    """


def _page_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if text:
        return text
    return response.content.decode("utf-8", errors="replace")


def detect_gone(root: BeautifulSoup | None, page_text: str) -> str:
    """Return a human reason when the page is a deletion notice, else ''."""
    if root is not None:
        return ""
    for marker, reason in GONE_MARKERS:
        if marker in page_text:
            return reason
    return ""


# 微信对「图片消息」（小绿书）和可疑请求一律换成这个验证页壳子：
# 页面只有 17 KB、没有 #js_content，正文在 secitptpage 的验证脚本里，抓不到。
VERIFY_MARKERS = ("secitptpage/template/verify.js", "TCaptcha.js", "cap_sid")


def detect_verify_page(page_text: str) -> str:
    """识别微信的人机验证页，返回给人看的原因；不是验证页时返回空串。"""
    if not page_text:
        return ""
    hits = sum(1 for marker in VERIFY_MARKERS if marker in page_text)
    if hits < 2:
        return ""
    if "image_detail" in page_text:
        return "这是公众号的图片消息，微信对外只返回人机验证页，拿不到正文和原图"
    return "微信返回人机验证页，这一次没拿到正文"


async def probe_source(url: str) -> dict[str, Any]:
    """Check whether the original page still exists, without writing anything."""
    headers = {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"}
    if "mp.weixin.qq.com" in url:
        headers.update(WECHAT_HEADERS)
    try:
        response = await request(url, max_bytes=4 * 1024 * 1024, headers=headers)
    except Exception as exc:
        text = str(exc)
        if "404" in text or "410" in text or "Not Found" in text:
            return {"exists": False, "reason": "原页面已返回 404，内容不存在"}
        raise RuntimeError(f"检查原文失败：{exc}") from None
    if "mp.weixin.qq.com" in url:
        soup = BeautifulSoup(response.content, "lxml")
        if soup.select_one("#js_content") is None:
            reason = detect_gone(None, _page_text(response))
            if reason:
                return {"exists": False, "reason": reason}
            return {"exists": True, "reason": "微信返回验证页，暂时无法确认原文状态"}
    return {"exists": True, "reason": ""}



def _wechat_video(html_text: str, soup: BeautifulSoup) -> dict[str, Any]:
    """Pull the video id, cover and mp4 sources out of a WeChat video article.

    A 视频号 article ships an empty `#js_content` shell; everything real lives in
    the inline `cgiData` blob.  The article is still worth keeping — the title,
    the cover and a playable link are the whole content of the post.
    """
    sources: list[dict[str, Any]] = []
    sizes = [int(x) for x in re.findall(r"filesize:\s*'(\d+)'", html_text)]
    urls = re.findall(r"url:\s*'([^']*mpvideo\.qpic\.cn[^']*?\.mp4[^']*)'", html_text)
    for index, raw in enumerate(dict.fromkeys(urls)):
        url = html.unescape(raw).replace("\\x26", "&")
        sources.append({"url": url, "bytes": sizes[index] if index < len(sizes) else 0,
                        "label": (re.search(r"\.(f\d+)\.mp4", url) or [None, ""])[1]})
    video_id = (re.search(r"video_id:\s*'(wxv_[0-9A-Za-z]+)'", html_text)
                or re.search(r"wxv_[0-9A-Za-z]+", html_text))
    if not sources and not video_id:
        return {}
    cover = _meta_content(soup, "og:image", "twitter:image")
    duration = (re.search(r"duration:\s*'?(\d+)'?", html_text) or [None, ""])[1]
    return {"video_id": video_id.group(1) if video_id and video_id.lastindex else (video_id.group(0) if video_id else ""),
            "cover": cover, "sources": sources, "duration_seconds": int(duration) if str(duration).isdigit() else None,
            "bytes": max((s["bytes"] for s in sources), default=0)}


async def _archive_wechat_video(item: dict[str, Any], folder: Path, title: str, author: str,
                                video: dict[str, Any], final_url: str) -> dict[str, Any]:
    """Keep the cover and the playable link; never mirror a 60 MB mp4."""
    settings = get_settings()
    images: list[dict[str, Any]] = []
    cover = video.get("cover") or ""
    if cover:
        downloaded = await _download_image(cover, 0, int(settings["max_image_mb"] * 1024 * 1024))
        if downloaded.get("local_path"):
            images.append(downloaded)
    # Play the lightest rendition: the link is short-lived anyway and a 58 MB
    # first frame is a worse experience than a 8 MB one on the same article.
    smallest = min((s for s in video.get("sources") or [] if s.get("bytes")), key=lambda s: s["bytes"], default=None)
    playback = (smallest or {}).get("url") or ""
    figure = ""
    if images:
        figure += f'<p><img src="{html.escape(images[0]["relative_path"], quote=True)}" alt="视频封面"></p>'
    if playback:
        # The signed mp4 link expires; the 原始页面 link above always works.
        figure += (f'<video controls preload="none" poster="'
                   f'{html.escape(images[0]["relative_path"], quote=True) if images else ""}" '
                   f'src="{html.escape(playback, quote=True)}" style="max-width:100%"></video>')
    size_text = ""
    if video.get("bytes"):
        size_text = f"，约 {video['bytes'] / 1024 / 1024:.0f} MB"
    body = (figure + f'<p>这是一条公众号视频（视频号 {html.escape(video.get("video_id") or "")}）'
            f'{size_text}。视频文件没有下载到本地，上面是原站直链，'
            f'链接过期时请点顶部的「原始页面」在微信里观看。</p>')
    html_path = atomic_write(folder / "reader.html", _reader_html(title, author, final_url, body))
    text = f"公众号视频：{title}"
    atomic_write(folder / "content.txt", text)
    metadata = {"images": images, "media_kind": "video",
                "video": {k: v for k, v in video.items() if k != "cover"},
                "archive_completeness": "video", "archived_at": now_iso(), "final_url": final_url,
                "warnings": [f"视频未下载，直链约 {size_text.lstrip('，') or '未知大小'}"]}
    atomic_write(folder / "metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2))
    return {"title": title, "author": author, "text": text, "html_path": str(html_path),
            "raw_path": None, "metadata": metadata}


def _share_card_archive(item: dict[str, Any], folder: Path, url: str, reason: str,
                        final_url: str = "") -> dict[str, Any]:
    """微信不给正文时，用分享卡片上的文字与封面拼一个能读的离线页。

    图片消息（小绿书）的正文就是图和一段说明，微信对外只发验证页；
    分享卡片里的 `description` 恰好就是那段说明，把它留下比记一条 error 有用：
    用户至少能看到这篇在讲什么，也能一键跳回微信。
    """
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    title = str(item.get("title") or "").strip() or "未命名"
    description = str(metadata.get("description") or "").strip()
    author = str(item.get("author") or "").strip()
    if len(description) < 20:
        raise ValueError(f"{reason}；分享卡片上也只有「{description[:16]}」这么短的文字，"
                         f"没有可归档的内容——这条只能回微信里看")

    paragraphs = [line.strip() for line in description.splitlines() if line.strip()]
    if len(paragraphs) <= 1:
        paragraphs = [description]
    body = "".join(f"<p>{html.escape(line)}</p>" for line in paragraphs)
    body += (f'<p class="meta">原文在这里：<a href="{html.escape(url, quote=True)}">'
             f'在微信里打开</a></p>')
    warning = f"{reason}。下面这段是分享卡片上的文字，不是抓到的正文；点上面的链接回微信看原图。"
    html_path = atomic_write(folder / "reader.html", _reader_html(title, author, url, body, warning))
    atomic_write(folder / "content.txt", description)
    atomic_write(folder / "content.md", f"# {title}\n\n{description}\n\n原文：{url}\n")
    result_metadata = {
        "images": [],
        "archive_completeness": "share_card",
        "degraded_reason": reason,
        "final_url": final_url or url,
        "archived_at": now_iso(),
    }
    atomic_write(folder / "metadata.json", json.dumps(result_metadata, ensure_ascii=False, indent=2))
    return {"title": title, "author": author, "published_at": None, "text": description,
            "html_path": str(html_path), "raw_path": None, "metadata": result_metadata}


async def archive_web(item: dict[str, Any]) -> dict[str, Any]:
    settings = get_settings()
    folder = item_directory(item["id"])
    url = item["url"]
    if "mp.weixin.qq.com" in url and "t=pages/" in url:
        # 这不是文章正文页（分享图片/视频的浏览器页），端点本身就不返回 HTML，
        # 重试多少次都一样；直接用卡片文字拼离线页，一次网络请求都不发。
        return _share_card_archive(item, folder, url,
                                   "这是公众号的图片/视频分享页（链接里带 t=pages/），"
                                   "不是文章正文页，微信不对外返回内容")
    headers = {"Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.5"}
    if "mp.weixin.qq.com" in url:
        # WeChat serves a 18 KB "environment abnormal" interstitial to unknown agents.
        headers.update(WECHAT_HEADERS)
    try:
        response = await request(url, max_bytes=int(settings["max_html_mb"] * 1024 * 1024), headers=headers)
    except Exception as exc:
        text = str(exc)
        if "404" in text or "410" in text or "Not Found" in text:
            raise SourceGone("原页面已返回 404，内容不存在") from None
        raise RuntimeError(f"直接抓取原文失败：{exc}") from None
    if response.content.startswith(b"%PDF-") or "application/pdf" in response.headers.get("content-type", ""):
        _, pdf_path = store_blob(response.content, ".pdf")
        from pypdf import PdfReader
        reader_pdf = PdfReader(str(pdf_path))
        text = _clean_text("\n\n".join(page.extract_text() or "" for page in reader_pdf.pages))
        title = item.get("title") or safe_name(Path(urlsplit(url).path).stem)
        body = f'<p>已归档 PDF，共 {len(reader_pdf.pages)} 页。</p><p><a href="{html.escape(url)}">打开原始 PDF</a></p>'
        html_path = atomic_write(folder / "reader.html", _reader_html(title, "", url, body))
        atomic_write(folder / "content.txt", text)
        return {"title": title, "author": "", "text": text, "html_path": str(html_path), "raw_path": str(pdf_path),
                "metadata": {"images": [], "archive_completeness": "pdf", "archived_at": now_iso()}}
    soup = BeautifulSoup(response.content, "lxml")
    title = _meta_content(soup, "og:title", "twitter:title") or (soup.title.get_text(" ", strip=True) if soup.title else "") or item.get("title") or "未命名"
    hostname = urlsplit(response.url).hostname or ""
    wechat = hostname.endswith("mp.weixin.qq.com")
    content_root = soup.select_one("#js_content") if wechat else None
    if wechat and content_root is None:
        page_text = _page_text(response)
        gone = detect_gone(None, page_text)
        if gone:
            raise SourceGone(gone)
        verify = detect_verify_page(page_text)
        if verify:
            if "image_detail" in page_text:
                # 图片消息（小绿书）本来就没有正文 HTML，重试也没用。
                return _share_card_archive(item, folder, url, verify, response.url)
            # 普通文章的验证页 = 这一刻被风控限流。文章还在，过一会儿再来。
            raise WechatNeedsVerification(
                "微信返回了人机验证页（本机这一刻被风控限流），正文还没拿到；"
                f"{WechatNeedsVerification.retry_after_minutes} 分钟后会自动重试")
        raise ValueError("微信返回的页面里没有正文，也不是验证页；本次只重试直接抓取，不会调用付费接口")
    root = content_root
    root = root or soup.find("article") or soup.find("main") or soup.body or soup
    author = _meta_content(soup, "author", "article:author")
    if wechat:
        name_tag = soup.select_one("#js_name")
        author = (name_tag.get_text(" ", strip=True) if name_tag else "") or author
    published = _meta_content(soup, "article:published_time", "publishdate", "pubdate") or None
    if wechat and content_root is not None and "share_notice_wrp" in (content_root.get("class") or []):
        # A 视频号 post: `#js_content` is an empty share shell, the real payload is
        # the inline cgiData blob (wxv_ id plus expiring mp4 links).
        video = _wechat_video(_page_text(response), soup)
        if video:
            return await _archive_wechat_video(item, folder, title, author, video, response.url)
    text = _clean_text(root.get_text("\n", strip=True))
    if len(text) < 200 and not wechat:
        import trafilatura
        extracted = trafilatura.extract(response.text, include_comments=False, include_tables=True, favor_recall=True)
        if extracted and len(extracted) > len(text):
            text = _clean_text(extracted)

    url_tags: dict[str, list[Any]] = {}
    skipped_images: list[dict[str, str]] = []
    for tag in root.find_all("img"):
        source = tag.get("data-src") or tag.get("data-original") or tag.get("src")
        if not source or source.startswith("data:"):
            continue
        image_url = urljoin(response.url, source)
        reason = junk_image_reason(tag, image_url)
        if reason:
            # Drop the node now: leaving an <img> with no src only produces a broken
            # placeholder in the offline reader.
            skipped_images.append({"url": image_url, "reason": reason})
            tag.decompose()
            continue
        url_tags.setdefault(image_url, []).append(tag)
    if len(text) < 20 and not url_tags:
        # An illustrated post can be nothing but pictures — a two-frame anatomy
        # plate has no prose at all and is still worth keeping.  Only a page with
        # neither prose nor figures is a genuine failure.
        if wechat:
            # 微信有时给一个空的 #js_content 空壳（正文在客户端里渲染）。空壳不是
            # 永久失败：先看是不是验证页，是就稍后重试；只有卡片文字实在没内容时才降级。
            verify = detect_verify_page(_page_text(response))
            if verify and "image_detail" not in _page_text(response):
                raise WechatNeedsVerification(
                    "微信返回了人机验证页（本机这一刻被风控限流），正文还没拿到；"
                    f"{WechatNeedsVerification.retry_after_minutes} 分钟后会自动重试")
            return _share_card_archive(item, folder, url,
                                       verify or "微信只返回了空壳页面，正文没取到", response.url)
        raise ValueError("没有提取到有效正文，页面上也没有可归档的配图；已保留任务以便重试，"
                         "不会伪造摘要或调用付费接口")
    # 0 表示不限；默认 8 张。以前 12 张时，长图文一篇就能吃掉几十 MB 配图。
    try:
        image_limit = int(settings.get("max_images_per_article") or 0)
    except (TypeError, ValueError):
        image_limit = 8
    candidates = list(url_tags.items())
    max_bytes = int(settings["max_image_mb"] * 1024 * 1024)
    semaphore = asyncio.Semaphore(4)

    async def bounded(url_image: str, index: int) -> dict[str, Any]:
        async with semaphore:
            return await _download_image(url_image, index, max_bytes)

    attempted: list[tuple[str, list[Any]]] = []
    images: list[dict[str, Any]] = []
    if image_limit <= 0:
        attempted = candidates
        images = list(await asyncio.gather(*(bounded(url_image, index)
                                             for index, (url_image, _tags) in enumerate(candidates))))
    else:
        # 配额只该卡「真正存下来的张数」，不该卡「试过的张数」。旧实现先截前 N 个
        # URL 再下载，一张微信空白占位图或一张 6 MB 的大图就白吃一个名额，长图文
        # 常常没到上限就停——后面整段操作步骤的截图全变成空 <img>。这里按批往后
        # 补位：只有落盘成功才计数，失败或空白图不占名额。
        batch_size = max(1, min(8, image_limit))
        attempt_cap = image_limit * 3 + 20
        cursor = 0
        saved = 0
        while cursor < len(candidates) and saved < image_limit and len(attempted) < attempt_cap:
            # 批大小按「还差几张」收窄：一批里多下下来的图会直接落进 blob，既白占
            # 磁盘又让存下来的张数超过用户设的上限，和这个设置的本意相反。
            batch = candidates[cursor:cursor + min(batch_size, image_limit - saved)]
            cursor += len(batch)
            offset = len(attempted)
            results = await asyncio.gather(*(bounded(url_image, offset + position)
                                             for position, (url_image, _tags) in enumerate(batch)))
            attempted.extend(batch)
            images.extend(results)
            saved += sum(1 for image in results if image.get("local_path"))
    unarchived: list[dict[str, Any]] = []
    for (image_url, tags), image in zip(attempted, images):
        if image.get("skipped"):
            # 空白占位、表情与分隔条：本来就不是文章内容，节点删掉，也不占配额。
            for tag in tags:
                tag.decompose()
            continue
        # WeChat sometimes carries the whole caption in the img alt text; keep it so
        # the figure grid still has something to show when the body has no 图N paragraph.
        alt = _image_alt(tags)
        if alt:
            image["alt"] = alt
        if image.get("error"):
            for tag in tags:
                unstored_figure(tag, image["index"], image_url, "下载失败")
            unarchived.append({"index": image["index"], "url": image_url, "alt": alt,
                               "reason": f"下载失败：{str(image['error'])[:120]}"})
            continue
        for tag in tags:
            tag["src"] = image["relative_path"]
            for attr in ("data-src", "data-original", "srcset", "data-srcset", "loading"):
                if attr in tag.attrs:
                    del tag[attr]
    # 没轮到下载的候选（超限或尝试预算用尽）：正文里也要留一条可点的原图地址。
    # 让图片「消失」比少存一个文件糟得多——教程类文章少一张截图，整步就没法照做。
    for index, (image_url, tags) in enumerate(candidates):
        if index < len(attempted):
            continue
        alt = _image_alt(tags)
        for tag in tags:
            unstored_figure(tag, index, image_url, "超出本篇配图上限")
        unarchived.append({"index": index, "url": image_url, "alt": alt,
                           "reason": f"超出本篇配图上限（{image_limit} 张）"})
    unarchived.sort(key=lambda entry: entry["index"])
    skipped_images.extend({"url": image["url"], "reason": image["skipped"]}
                          for image in images if image.get("skipped"))
    _sanitize(root)
    raw_path = write_raw(folder, response.content)
    html_path = atomic_write(folder / "reader.html", _reader_html(title, author, response.url, str(root)))
    atomic_write(folder / "content.txt", text)
    markdown = f"# {title}\n\n作者/来源：{author}\n\n原始链接：{response.url}\n\n---\n\n{text}\n"
    atomic_write(folder / "content.md", markdown)
    kept_images = [image for image in images if image.get("local_path") or image.get("error")]
    failed = [image for image in kept_images if image.get("error")]
    if not text.strip() and kept_images and not failed:
        completeness = "images_only"
    elif kept_images and not failed:
        completeness = "full_text_and_images"
    elif kept_images:
        completeness = "full_text_partial_images"
    else:
        completeness = "full_text"
    warnings: list[str] = []
    if failed:
        warnings.append(f"{len(failed)} 张图片下载失败，正文里保留了原图地址")
    over = len(unarchived) - len(failed)
    if over > 0:
        warnings.append(f"另有 {over} 张配图超出每篇 {image_limit} 张的上限，没有下载；"
                        f"正文里保留了原图地址，可在条目里一键补下")
    metadata = {"images": kept_images, "warnings": warnings,
                "archive_completeness": completeness, "archived_at": now_iso(), "final_url": response.url}
    if unarchived:
        # 补下就靠这份清单：正文序号 + 原图地址 + alt，一个都不丢。
        metadata["unarchived_images"] = unarchived
    if skipped_images:
        metadata["skipped_images"] = skipped_images[:40]
    atomic_write(folder / "metadata.json", json.dumps(metadata, ensure_ascii=False, indent=2))
    return {"title": title, "author": author, "published_at": published, "text": text,
            "html_path": str(html_path), "raw_path": str(raw_path), "metadata": metadata}


async def archive_item(item: dict[str, Any]) -> dict[str, Any]:
    if item.get("kind") == "video" or item.get("metadata", {}).get("bvid"):
        from .video import archive_bilibili
        return await archive_bilibili(item)
    return await archive_web(item)


# 一次补下的上限：一篇 300 张图的长教程全下要几分钟，请求一直挂着不合适。
# 剩下的留在 metadata 里，用户可以再点一次。
MAX_BACKFILL_IMAGES = 200


def _missing_link(index: int, url: str) -> str:
    return (f'<a href="{html.escape(url, quote=True)}" data-fig="{index}">'
            f"配图 {index + 1} 未存到本地 · 点此打开原图</a>")


def _adopt_missing_images(row: dict[str, Any], metadata: dict[str, Any], html_path: Path,
                          write: bool = True) -> list[dict[str, Any]]:
    """给旧归档补出「哪些图没存」的清单。

    2026-11 之前的归档没有 unarchived_images，正文里只剩一堆空 <img>（src 是微信
    的 data: 占位，清洗时被删）。raw 快照还在，按同样的 junk 规则重新解析候选，再
    和 reader.html 里的 <img> 对齐。不能简单按「第 k 个 img = 第 k 个候选」：归档
    时空白占位图被 decompose 掉了，节点会少，后面全体错位一张——补下就变成图文
    不符。metadata.images 的 index 是归档时的候选序号，用它反推出哪些位置是空白
    图，把候选压成「正文里真正出现过的图」再逐一对齐；长度对不上就干脆不补。
    """
    raw = read_raw_text(row.get("raw_path"))
    if not raw:
        return []
    soup = BeautifulSoup(raw, "lxml")
    root = soup.select_one("#js_content") or soup.find("article") or soup.find("main") or soup.body or soup
    final_url = metadata.get("final_url") or row.get("url") or ""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tag in root.find_all("img"):
        source = tag.get("data-src") or tag.get("data-original") or tag.get("src")
        if not source or source.startswith("data:"):
            continue
        absolute = urljoin(final_url, source)
        if junk_image_reason(tag, absolute) or absolute in seen:
            continue
        seen.add(absolute)
        candidates.append((absolute, _image_alt([tag])))
    if not candidates:
        return []
    content = html_path.read_text(encoding="utf-8", errors="replace")
    article = re.search(r"<article>(.*?)</article>", content, re.S)
    if not article:
        return []
    body_start, body_end = article.start(1), article.end(1)
    matches = [match for match in re.finditer(r"<img\b[^>]*>", content)
               if body_start <= match.start() < body_end]
    known = {int(image["index"]) for image in (metadata.get("images") or [])
             if isinstance(image.get("index"), int)}
    attempted = min(max(known) + 1, len(candidates)) if known else 0
    skipped = {index for index in range(attempted) if index not in known}
    visible = [index for index in range(len(candidates)) if index not in skipped]
    with_src = sum(1 for match in matches if re.search(r"\bsrc=", match.group(0)))
    saved = sum(1 for image in (metadata.get("images") or []) if image.get("local_path"))
    if len(matches) != len(visible) or with_src != saved:
        # 结构已经对不上（triage 删过节点、reader 被重建过），宁可这次不补，也不要
        # 把图填到错位置——图文不符比缺图更难发现。
        return []
    pending: list[dict[str, Any]] = []
    # 倒序替换：前面的偏移不受影响，不用重算位置。
    for position in range(len(visible) - 1, -1, -1):
        if re.search(r"\bsrc=", matches[position].group(0)):
            continue
        index = visible[position]
        url_image, alt = candidates[index]
        content = (content[:matches[position].start()] + _missing_link(index, url_image)
                   + content[matches[position].end():])
        pending.append({"index": index, "url": url_image, "alt": alt, "reason": "历史归档未保存"})
    if pending and write:
        atomic_write(html_path, content)
    pending.reverse()
    return pending


async def backfill_images(db: Any, item_id: str, max_images: int = MAX_BACKFILL_IMAGES,
                          allow_adopt: bool = False) -> dict[str, Any]:
    """把「每篇最多存 N 张」截掉的配图补下来。

    上限是为了省磁盘，不是为了让文章残缺。归档时超出上限的图都记在
    metadata.unarchived_images 里（正文原位还留着可点的原图地址），这里按需下载、
    回填正文，并更新 metadata——补不下来的继续留在清单里，随时可以再试。
    """
    from ..utils import json_loads, stable_json

    row = db.one("SELECT id,url,html_path,raw_path,metadata_json FROM items WHERE id=?", (item_id,))
    if not row:
        raise ValueError("条目不存在")
    html_path = Path(row.get("html_path") or "")
    if not html_path.is_file():
        raise ValueError("这篇还没有离线阅读页，先补全文再补配图")
    metadata = json_loads(row.get("metadata_json"), {}) or {}
    pending = [dict(entry) for entry in (metadata.get("unarchived_images") or []) if entry.get("url")]
    if not pending:
        # 旧归档没有清单，只能按 raw 快照反推位置。这条路带猜测成分，只在修历史
        # 数据的脚本里显式打开；界面上点「补下缺图」永远不会去猜。
        if not allow_adopt:
            return {"saved": 0, "failed": 0, "remaining": 0, "complete": True}
        pending = _adopt_missing_images(row, metadata, html_path)
    if not pending:
        return {"saved": 0, "failed": 0, "remaining": 0, "complete": True}

    settings = get_settings()
    max_bytes = int(settings["max_image_mb"] * 1024 * 1024)
    semaphore = asyncio.Semaphore(4)

    async def download(entry: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            return await _download_image(entry["url"], int(entry["index"]), max_bytes)

    existing = {image.get("url"): image for image in (metadata.get("images") or [])
                if image.get("local_path")}
    queued = [entry for entry in pending if entry["url"] not in existing][:max(0, int(max_images))]
    results = await asyncio.gather(*(download(entry) for entry in queued)) if queued else []

    saved: list[dict[str, Any]] = []
    still: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for entry, image in zip(queued, results):
        if image.get("local_path"):
            image["alt"] = entry.get("alt") or image.get("alt") or ""
            saved.append(image)
            metadata.setdefault("images", []).append(image)
        elif image.get("skipped"):
            # 补下来才发现是空白占位/表情：本来就不是文章内容，正文里那条链接也一起
            # 收掉，别让它一直顶在「还有 N 张没下来」里。
            dropped.append(entry)
        else:
            still.append({**entry, "reason": str(image.get("error") or "下载失败")[:120]})
    # 已经存过同 URL 的图（重新归档留下的）也把正文节点补上，别重复下载。
    pending_urls = {entry["url"] for entry in pending}
    saved.extend(image for url_image, image in existing.items() if url_image in pending_urls)
    # 本次没轮到的（超过 MAX_BACKFILL_IMAGES 的）继续留着。
    attempted = {entry["url"] for entry in queued}
    still.extend(entry for entry in pending
                 if entry["url"] not in attempted and entry["url"] not in existing)

    if saved or dropped:
        content = html_path.read_text(encoding="utf-8", errors="replace")
        for image in saved:
            relative = html.escape(str(image["relative_path"]), quote=True)
            content = re.sub(r'<a[^>]*data-fig="%d"[^>]*>.*?</a>' % int(image["index"]),
                             f'<img src="{relative}"/>', content, flags=re.S)
        for entry in dropped:
            content = re.sub(r'<a[^>]*data-fig="%d"[^>]*>.*?</a>' % int(entry["index"]), "",
                             content, flags=re.S)
        atomic_write(html_path, content)

    metadata["unarchived_images"] = still
    if not still:
        metadata.pop("unarchived_images", None)
    warnings = [text for text in (metadata.get("warnings") or []) if "配图" not in text]
    if still:
        warnings.append(f"还有 {len(still)} 张配图未存到本地，正文里保留了原图地址")
    metadata["warnings"] = warnings
    db.execute("UPDATE items SET metadata_json=? WHERE id=?", (stable_json(metadata), item_id))
    sidecar = html_path.with_name("metadata.json")
    if sidecar.parent.is_dir():
        atomic_write(sidecar, json.dumps(metadata, ensure_ascii=False, indent=2))
    return {"saved": len(saved), "failed": len(still), "dropped": len(dropped),
            "remaining": len(still), "complete": not still}


def drop_archived_images(db: Any, item_id: str, indexes: list[int], note: str = "") -> int:
    """Remove images the vision pass judged to be ads, contact cards or decoration.

    The metadata list is the single source of truth for the reader, the figure grid
    and the analysis prompt, so all three lose the image at once.  Blobs are only
    unlinked when no other item references the same content hash.
    """
    from ..utils import json_loads, stable_json
    row = db.one("SELECT metadata_json,html_path FROM items WHERE id=?", (item_id,))
    if not row:
        return 0
    wanted = {int(index) for index in indexes}
    metadata = json_loads(row["metadata_json"], {}) or {}
    removed = [image for image in (metadata.get("images") or [])
               if image.get("index") in wanted and image.get("local_path")]
    if not removed:
        return 0
    metadata["images"] = [image for image in (metadata.get("images") or []) if image not in removed]
    metadata["image_triage"] = {"dropped": len(removed), "note": note[:300], "at": now_iso()}
    db.execute("UPDATE items SET metadata_json=? WHERE id=?", (stable_json(metadata), item_id))
    relatives = {image.get("relative_path") for image in removed if image.get("relative_path")}
    html_path = row.get("html_path")
    if relatives and html_path and Path(html_path).is_file():
        content = Path(html_path).read_text(encoding="utf-8")
        for relative in relatives:
            content = re.sub(r'<img[^>]*src="' + re.escape(relative) + r'"[^>]*>', "", content)
        atomic_write(Path(html_path), content)
    for image in removed:
        path = Path(image.get("local_path") or "")
        if not path.is_file():
            continue
        digest = path.stem
        shared = db.one("SELECT COUNT(*) c FROM items WHERE id<>? AND metadata_json LIKE ?",
                        (item_id, f"%{digest}%"))
        if shared and int(shared["c"]) == 0:
            try:
                purge.unlink(path)
            except OSError:
                pass
    return len(removed)
