import { useEffect, useRef, useState } from "react";

import { can as hasPermission, type Permission } from "./lib/permissions";

type Source = {
  chunk_id: string;
  doc_id?: string | null;
  filename?: string;
  page_no?: number;
  bbox?: string | null;
  content?: string;
  score?: number;
  confidence?: number;
  // kb = 知识库命中；attachment = 本轮随问题上传的附件
  kind?: "kb" | "attachment";
};

// 附件解析结果（后端 attachments 事件）：ok=false 时带失败原因
type AttachMeta = {
  name: string;
  ok: boolean;
  chunks?: number;
  total_chunks?: number;
  truncated?: boolean;
  error?: string;
};

type Msg = {
  role: "user" | "bot";
  text: string;
  sources?: Source[];
  event_id?: string;
  feedback?: number;
  confidence?: number;
  attachments?: string[];
  attachNotes?: AttachMeta[];
};

type Conversation = {
  id: string;
  title: string;
  msgs: Msg[];
  createdAt: number;
};

const STATUS_MAP: Record<string, string> = {
  pending: "排队中",
  parsing: "解析中",
  ready: "已就绪",
  failed: "失败",
};

// 登录态（含 token）只放 sessionStorage：关闭标签页即清除，不在 localStorage 长期明文留存
const SS_USER = "multirag.user";

// 主题偏好（light / dark）只影响视觉，存 localStorage 长期保留
const THEME_KEY = "multirag.theme";

// ---------- PDF 高亮预览弹窗 ----------
function PdfPreview({ source, token, onClose }: { source: Source; token: string; onClose: () => void }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    let cancelled = false;
    const pageNo = source.page_no || 1;
    const bbox = source.bbox; // "x1,y1,x2,y2" (72dpi 坐标系)

    async function render() {
      // 动态加载 pdf.js（3.x 用 legacy 路径，兼容老浏览器）
      const pdfjsLib = await import("pdfjs-dist/legacy/build/pdf");
      pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
        "pdfjs-dist/legacy/build/pdf.worker.min.js",
        import.meta.url
      ).toString();

      const resp = await fetch(`/api/documents/${source.doc_id}/file`, {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!resp.ok) return;
      const buf = await resp.arrayBuffer();
      const pdf = await pdfjsLib.getDocument({ data: buf }).promise;
      if (cancelled) return;
      const page = await pdf.getPage(pageNo);
      if (cancelled) return;

      const viewport = page.getViewport({ scale: 1.5 });
      const canvas = canvasRef.current;
      if (!canvas) return;
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      const ctx = canvas.getContext("2d")!;
      await page.render({ canvasContext: ctx, viewport }).promise;

      // 叠加高亮框
      if (bbox) {
        const [x1, y1, x2, y2] = bbox.split(",").map(Number);
        // bbox 是 72dpi，viewport.scale=1.5，且 PDF 坐标系 y 轴朝上
        const scale = 1.5;
        const px = x1 * scale;
        const py = viewport.height - y2 * scale;
        const pw = (x2 - x1) * scale;
        const ph = (y2 - y1) * scale;
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 3;
        ctx.strokeRect(px, py, pw, ph);
        ctx.fillStyle = "rgba(239,68,68,0.15)";
        ctx.fillRect(px, py, pw, ph);
      }
    }
    render().catch((e) => console.error("PDF 渲染失败", e));
    return () => { cancelled = true; };
  }, [source, token]);

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <b className="modal-title">{source.filename} · 第 {source.page_no || 1} 页</b>
          <div className="doc-preview-head-acts">
            <button
              className="btn btn-sm"
              onClick={() => downloadOriginal(source.doc_id!, source.filename || "文档.pdf", token)}
              title="下载原文件"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 3.4v11" />
                <path d="M7.6 10.4 12 14.8l4.4-4.4" />
                <path d="M4.4 19.6h15.2" />
              </svg>
              下载
            </button>
            <span className="modal-close" onClick={onClose}>✕ 关闭</span>
          </div>
        </div>
        <canvas ref={canvasRef} className="pdf-canvas" />
      </div>
    </div>
  );
}

// ---------- 文档库：原文件预览 / 下载 ----------
type DocRef = { doc_id: string; filename: string };

const IMAGE_EXTS = ["png", "jpg", "jpeg", "bmp", "tif", "tiff", "webp"];
const TEXT_EXTS = ["txt", "md", "csv", "json", "log"];

const extOf = (filename: string) => (filename.split(".").pop() || "").toLowerCase();

// 预览按扩展名分流：pdf → pdf.js 首页；图片 → <img>；纯文本 → <pre>；其余给下载提示
function previewKind(filename: string): "pdf" | "image" | "text" | "unsupported" {
  const ext = extOf(filename);
  if (ext === "pdf") return "pdf";
  if (IMAGE_EXTS.includes(ext)) return "image";
  if (TEXT_EXTS.includes(ext)) return "text";
  return "unsupported";
}

// 原文件下载：接口要 Bearer 头，不能直接用 <a href> 打开，所以先取 Blob 再触发下载
async function downloadOriginal(docId: string, filename: string, token: string) {
  try {
    const resp = await fetch(`/api/documents/${docId}/file`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!resp.ok) { alert("下载失败"); return; }
    const url = URL.createObjectURL(await resp.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } catch {
    alert("下载失败");
  }
}

// CSV 原文按行拆列渲染成表格，比堆在 <pre> 里可读得多（不支持引号包裹的复杂 CSV）
function CsvTable({ text }: { text: string }) {
  const rows = text
    .split(/\r?\n/)
    .filter((line) => line.trim() !== "")
    .map((line) => line.split(","));
  if (rows.length === 0) return <div className="doc-preview-hint">文件为空</div>;
  const [head, ...body] = rows;
  return (
    <div className="doc-preview-table-wrap">
      <table className="doc-preview-table">
        <thead>
          <tr>{head.map((c, i) => <th key={i}>{c}</th>)}</tr>
        </thead>
        <tbody>
          {body.map((r, ri) => (
            <tr key={ri}>{head.map((_, ci) => <td key={ci}>{r[ci] ?? ""}</td>)}</tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function DocPreviewModal({ doc, token, onClose }: { doc: DocRef; token: string; onClose: () => void }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const kind = previewKind(doc.filename);
  const [text, setText] = useState<string | null>(null);
  const [imgUrl, setImgUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    const controller = new AbortController();

    async function load() {
      if (kind === "unsupported") return;
      const resp = await fetch(`/api/documents/${doc.doc_id}/file`, {
        headers: { Authorization: `Bearer ${token}` },
        signal: controller.signal,
      });
      if (!resp.ok) {
        if (!cancelled) setFailed(true);
        return;
      }

      if (kind === "text") {
        const buf = await resp.arrayBuffer();
        if (cancelled) return;
        setText(new TextDecoder("utf-8").decode(buf));
        return;
      }

      if (kind === "image") {
        const blob = await resp.blob();
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        setImgUrl(objectUrl);
        return;
      }

      // pdf：只渲染第 1 页，不做 bbox 高亮（文档列表没有定位信息）
      const pdfjsLib = await import("pdfjs-dist/legacy/build/pdf");
      pdfjsLib.GlobalWorkerOptions.workerSrc = new URL(
        "pdfjs-dist/legacy/build/pdf.worker.min.js",
        import.meta.url
      ).toString();
      const buf = await resp.arrayBuffer();
      const pdf = await pdfjsLib.getDocument({ data: buf }).promise;
      if (cancelled) return;
      const page = await pdf.getPage(1);
      if (cancelled) return;
      const viewport = page.getViewport({ scale: 1.5 });
      const canvas = canvasRef.current;
      if (!canvas) return;
      canvas.width = viewport.width;
      canvas.height = viewport.height;
      await page.render({ canvasContext: canvas.getContext("2d")!, viewport }).promise;
    }

    load().catch((e) => {
      if (cancelled) return;
      console.error("文档预览失败", e);
      setFailed(true);
    });

    return () => {
      cancelled = true;
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [doc.doc_id, kind, token]);

  return (
    <div className="modal-mask" onClick={onClose}>
      <div className="modal-card doc-preview-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <b className="modal-title" title={doc.filename}>{doc.filename}</b>
          <div className="doc-preview-head-acts">
            <button
              className="btn btn-sm"
              onClick={() => downloadOriginal(doc.doc_id, doc.filename, token)}
              title="下载原文件"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M12 3.4v11" />
                <path d="M7.6 10.4 12 14.8l4.4-4.4" />
                <path d="M4.4 19.6h15.2" />
              </svg>
              下载
            </button>
            <span className="modal-close" onClick={onClose}>✕ 关闭</span>
          </div>
        </div>
        <div className="doc-preview-body">
          {kind === "unsupported" ? (
            <div className="doc-preview-hint">该格式不支持在线预览，请下载查看</div>
          ) : failed ? (
            <div className="doc-preview-hint">预览失败，请稍后重试</div>
          ) : kind === "text" ? (
            text === null ? (
              <div className="doc-preview-hint">加载中…</div>
            ) : /\.csv$/i.test(doc.filename) ? (
              <CsvTable text={text} />
            ) : (
              <pre className="doc-preview-pre">{text}</pre>
            )
          ) : kind === "image" ? (
            imgUrl ? <img className="doc-preview-img" src={imgUrl} alt={doc.filename} /> : <div className="doc-preview-hint">加载中…</div>
          ) : (
            <canvas ref={canvasRef} className="pdf-canvas" />
          )}
        </div>
      </div>
    </div>
  );
}

// 后端生成的会话 id 是 UUID（36 位）；本地新建会话用时间戳 id，尚未落库
const isServerConv = (id: string) => id.length > 20;

function newConv(): Conversation {
  return { id: Date.now().toString(), title: "新对话", msgs: [], createdAt: Date.now() };
}

// ---------- 登录页 ----------
export function LoginPage({ onLogin }: { onLogin: (u: any) => void }) {
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");

  const submit = async () => {
    setErr("");
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (r.ok) {
      const u = await r.json();
      sessionStorage.setItem(SS_USER, JSON.stringify(u));
      onLogin(u);
    } else {
      setErr("用户名或密码错误");
    }
  };

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="login-logo">MR</div>
        <h2 className="login-title">Multi-RAG 知识库</h2>
        <p className="login-sub">企业知识库问答系统 · 请登录</p>
        <input
          className="input"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          placeholder="用户名"
        />
        <input
          className="input"
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && submit()}
          placeholder="密码"
        />
        {err && <div className="form-error">{err}</div>}
        <button className="btn btn-primary btn-block" onClick={submit}>
          登录
        </button>
        <div className="login-foot">
          测试账号：admin / hr / finance / rd（口令见 .env 的 SEED_*_PASSWORD）
        </div>
      </div>
    </div>
  );
}

export default function App() {
  const [user, setUser] = useState<any>(() => {
    try { return JSON.parse(sessionStorage.getItem(SS_USER) || "null"); } catch { return null; }
  });
  // 默认浅色主题；切换后写回 localStorage，并把主题挂到 <html data-theme> 上
  const [theme, setTheme] = useState<"light" | "dark">(() => {
    try { return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light"; } catch { return "light"; }
  });
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem(THEME_KEY, theme); } catch {}
  }, [theme]);
  const [view, setView] = useState<"chat" | "admin">("chat");
  const [convs, setConvs] = useState<Conversation[]>([]);
  const [currentId, setCurrentId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [docs, setDocs] = useState<any[]>([]);
  // 上传命中内容去重时的提示文案
  const [uploadHint, setUploadHint] = useState("");
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<Source | null>(null);
  // 文档库里的原文件预览（PDF 首页 / 图片 / 纯文本）
  const [docPreview, setDocPreview] = useState<DocRef | null>(null);
  const [depts, setDepts] = useState<any[]>([]);
  const [uploadDept, setUploadDept] = useState<string>("");
  // 对话附件：随问题一起发送，默认不入库（勾选"同时入库"才落库）
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [saveToKb, setSaveToKb] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);
  const attachRef = useRef<HTMLInputElement>(null);
  const msgEndRef = useRef<HTMLDivElement>(null);

  const current = convs.find((c) => c.id === currentId);
  const msgs = current?.msgs ?? [];
  // 权限点由后端下发（登录响应与 /api/auth/me 同一套值），前端只按能力显示入口，
  // 不再自己判断 role === "admin"；老会话没有 perms 时按"只读"处理（不显示任何管理入口）
  const can = (perm: Permission) => hasPermission(user, perm);

  // 刷新页面后沿用的登录态可能是旧版本（没有 perms），拉一次 /api/auth/me 校准权限点；
  // 管理员改了角色也能在下一次刷新时生效，不必重新登录
  useEffect(() => {
    if (!user?.token) return;
    fetch("/api/auth/me", { headers: { Authorization: `Bearer ${user.token}` } })
      .then((r) => (r.ok ? r.json() : null))
      .then((me) => {
        if (!me) return;
        const next = { ...user, ...me };
        sessionStorage.setItem(SS_USER, JSON.stringify(next));
        setUser(next);
      })
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user?.token]);

  // 会话现在存后端 PG 表（多设备同步），localStorage 仅作离线缓存
  useEffect(() => {
    if (!user) return;
    // 从后端拉会话列表
    fetch("/api/conversations", { headers: { Authorization: `Bearer ${user.token}` } })
      .then((r) => {
        if (r.status === 401) {
          // 会话已过期（后端有绝对有效期），回到登录页
          sessionStorage.removeItem(SS_USER);
          setUser(null);
          return [];
        }
        return r.ok ? r.json() : [];
      })
      .then((rows) => {
        if (rows && rows.length > 0) {
          const cs: Conversation[] = rows.map((r: any) => ({
            id: r.id,
            title: r.title,
            msgs: r.messages || [],
            createdAt: new Date(r.updated_at).getTime(),
          }));
          setConvs(cs);
          setCurrentId(cs[0].id);
        } else {
          const conv = newConv();
          setConvs([conv]);
          setCurrentId(conv.id);
        }
      });
    loadDocs();
  }, [user]);

  // 会话变化时防抖同步到后端
  useEffect(() => {
    if (!user || convs.length === 0) return;
    const t = setTimeout(() => {
      const c = convs.find((x) => x.id === currentId);
      if (!c) return;
      fetch("/api/conversations/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${user.token}` },
        body: JSON.stringify({ conv_id: isServerConv(c.id) ? c.id : null, title: c.title, messages: c.msgs }),
      }).catch(() => {});
    }, 1000);
    return () => clearTimeout(t);
  }, [convs, currentId, user]);

  useEffect(() => {
    const hasParsing = docs.some((d) => d.status === "parsing" || d.status === "pending");
    if (!hasParsing) return;
    const t = setInterval(loadDocs, 3000);
    return () => clearInterval(t);
  }, [docs]);

  useEffect(() => { msgEndRef.current?.scrollIntoView({ behavior: "smooth" }); }, [msgs]);

  const authHeaders = () => ({
    "Content-Type": "application/json",
    Authorization: `Bearer ${user.token}`,
  });

  const updateCurrentMsgs = (updater: (m: Msg[]) => Msg[]) => {
    setConvs((cs) => cs.map((c) => (c.id === currentId ? { ...c, msgs: updater(c.msgs) } : c)));
  };

  const loadDocs = async () => {
    const r = await fetch("/api/documents", { headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) setDocs(await r.json());
  };

  const deleteDoc = async (docId: string, filename: string) => {
    if (!window.confirm(`确定删除「${filename}」吗？将同时删除其向量索引。`)) return;
    const r = await fetch(`/api/documents/${docId}`, { method: "DELETE", headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) { loadDocs(); return; }
    // 403 可能是"公开文档仅管理员可删除"或"只能删本部门"，把后端原因直接告知
    const body = await r.json().catch(() => null);
    alert(body?.detail ? `删除失败：${body.detail}` : "删除失败，请稍后重试");
  };

  const ask = async () => {
    if (!input.trim() || busy) return;
    const q = input.trim();
    const filesToSend = pendingFiles;
    setInput("");
    setPendingFiles([]);
    setBusy(true);

    // 确保有当前会话
    let cid = currentId;
    if (!cid) {
      const conv = newConv();
      setConvs((cs) => (cs.length > 0 ? cs : [conv]));
      setCurrentId(conv.id);
      cid = conv.id;
    }

    updateCurrentMsgs((m) => [
      ...m,
      { role: "user", text: q, attachments: filesToSend.map((f) => f.name) },
    ]);
    updateCurrentMsgs((m) => [...m, { role: "bot", text: "" }]);

    try {
      // 有附件走 multipart（附件当轮解析）；没有附件走原来的 JSON 接口
      let res: Response;
      if (filesToSend.length > 0) {
        const fd = new FormData();
        fd.append("question", q);
        filesToSend.forEach((f) => fd.append("files", f));
        if (saveToKb) fd.append("save_to_kb", "true");
        res = await fetch("/api/qa/ask/with-files", {
          method: "POST",
          headers: { Authorization: `Bearer ${user.token}` },
          body: fd,
        });
      } else {
        res = await fetch("/api/qa/ask", {
          method: "POST",
          headers: authHeaders(),
          body: JSON.stringify({ question: q }),
        });
      }

      if (res.status === 401) {
        sessionStorage.removeItem(SS_USER);
        setUser(null);
        return;
      }

      if (!res.ok) {
        // 400（类型/大小/解析失败）与 403（无入库权限）要把后端原因直接告诉用户
        const body = await res.json().catch(() => null);
        updateCurrentMsgs((m) => {
          const copy = [...m];
          copy[copy.length - 1] = {
            role: "bot",
            text: `⚠️ ${body?.detail || "请求失败，请稍后重试"}`,
          };
          return copy;
        });
        return;
      }

      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let botText = "";
      let sources: Source[] = [];
      let attachNotes: AttachMeta[] = [];
      let eventId = "";
      let confidence = 0;

      let buffer = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split("\n\n");
        buffer = events.pop() || "";
        for (const ev of events) {
          const lines = ev.split("\n");
          let event = "message";
          let data = "";
          for (const ln of lines) {
            if (ln.startsWith("event:")) event = ln.slice(6).trim();
            if (ln.startsWith("data:")) data += ln.slice(5).trim();
          }
          if (!data) continue;
          if (event === "attachments") {
            // 附件解析结果 + 已入库的文档；入库后刷新左侧文档库
            try {
              const j = JSON.parse(data);
              attachNotes = j.attachments || [];
              if ((j.saved_docs || []).length > 0) setTimeout(loadDocs, 800);
            } catch {}
          } else if (event === "sources") {
            sources = JSON.parse(data);
          } else if (event === "error") {
            // 后端在 LLM 失败时发 error 事件，避免前端只看到连接断掉
            try {
              const j = JSON.parse(data);
              if (j.event_id) eventId = j.event_id;
              botText = botText || `⚠️ ${j.message || "生成失败，请稍后重试"}`;
            } catch {}
          } else if (event === "done") {
            try {
              const j = JSON.parse(data);
              eventId = j.event_id;
              confidence = j.confidence ?? 0;
            } catch {}
          } else {
            try {
              const j = JSON.parse(data);
              if (j.token) botText += j.token;
            } catch {}
          }
          updateCurrentMsgs((m) => {
            const copy = [...m];
            copy[copy.length - 1] = {
              role: "bot",
              text: botText,
              sources,
              event_id: eventId,
              confidence,
              attachNotes,
            };
            return copy;
          });
        }
      }
      setConvs((cs) => cs.map((c) => (c.id === currentId && c.title === "新对话" ? { ...c, title: q.slice(0, 24) } : c)));
    } catch {
      updateCurrentMsgs((m) => {
        const copy = [...m];
        copy[copy.length - 1] = { role: "bot", text: "⚠️ 请求失败，请检查后端服务。" };
        return copy;
      });
    } finally {
      setBusy(false);
    }
  };

  const sendFeedback = async (eventId: string, feedback: number) => {
    if (!eventId) return;
    const r = await fetch("/api/qa/feedback", {
      method: "POST",
      headers: authHeaders(),
      body: JSON.stringify({ event_id: eventId, feedback }),
    });
    if (!r.ok && r.status !== 401) {
      // 列表接口失败时静默会让人以为按钮没用，这里明确提示
      alert("反馈提交失败，请稍后重试");
      return;
    }
    updateCurrentMsgs((m) => m.map((msg) => (msg.event_id === eventId ? { ...msg, feedback } : msg)));
  };

  const upload = async (f: File) => {
    // 有 dept:assign 权限（admin）可从下拉框选部门；其余角色由后端强制归到自己部门
    const deptId = can("dept:assign") ? uploadDept : null;
    setUploadHint("");
    const fd = new FormData();
    fd.append("file", f);
    if (deptId) fd.append("dept_id", deptId);
    const r = await fetch("/api/documents/upload", { method: "POST", body: fd, headers: { Authorization: `Bearer ${user.token}` } });
    if (r.ok) {
      const body = await r.json().catch(() => null);
      // 后端按内容哈希去重：同部门同内容直接复用已有文档，这里要明确告诉用户
      if (body?.deduplicated) setUploadHint(`已存在同内容文档（${f.name}），直接复用，未重复入库`);
      loadDocs(); setTimeout(loadDocs, 2000); return;
    }
    // 413（超大小上限）/ 400（类型不支持）要把后端原因告诉用户，而不是笼统的"上传失败"
    const body = await r.json().catch(() => null);
    alert(body?.detail ? `上传失败：${body.detail}` : "上传失败");
  };

  const newChat = () => {
    const conv = newConv();
    setConvs((cs) => [conv, ...cs]);
    setCurrentId(conv.id);
  };

  const deleteConv = (id: string, title: string) => {
    if (!window.confirm(`删除会话「${title}」？（数据库审计记录仍保留）`)) return;
    // 先本地移除：同时让同步 effect 清理掉待触发的定时器，避免刚删的会话又被写回后端
    setConvs((cs) => {
      const next = cs.filter((c) => c.id !== id);
      if (currentId === id) setCurrentId(next[0]?.id ?? null);
      return next;
    });
    // 已落库的会话还要删掉后端记录，否则刷新后会重新拉回来
    if (isServerConv(id)) {
      fetch(`/api/conversations/${id}`, {
        method: "DELETE",
        headers: { Authorization: `Bearer ${user.token}` },
      })
        .then((r) => {
          if (!r.ok && r.status !== 401) alert("删除失败，请刷新后重试");
        })
        .catch(() => alert("删除失败，请刷新后重试"));
    }
  };

  const logout = () => {
    fetch("/api/auth/logout", { method: "POST", headers: { Authorization: `Bearer ${user.token}` } });
    sessionStorage.removeItem(SS_USER);
    setUser(null);
  };

  if (!user) return <LoginPage onLogin={setUser} />;

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">MR</div>
          <h2 className="brand-title">Multi-RAG 知识库</h2>
        </div>

        <div className="user-chip">
          <span className="user-avatar">👤</span>
          <span className="user-name">{user.username} · {user.dept_name || "全部部门"}</span>
          <button className="link-btn" onClick={logout}>退出</button>
        </div>

        <nav className="nav">
          <button className={`nav-item${view === "chat" ? " active" : ""}`} onClick={() => setView("chat")} title="问答">
            <span className="nav-ico">💬</span>{" "}<span className="nav-label">问答</span>
          </button>
          {can("audit:read") && (
            <button className={`nav-item${view === "admin" ? " active" : ""}`} onClick={() => setView("admin")} title="管理后台">
              <span className="nav-ico">📊</span>{" "}<span className="nav-label">管理后台</span>
            </button>
          )}
        </nav>

        <div className="side-actions">
          {can("doc:upload") && (
            <button className="btn btn-sm btn-block" onClick={() => fileRef.current?.click()} title="上传文档">
              <span>📄</span>{" "}<span className="btn-label">上传文档</span>
            </button>
          )}
          {can("dept:assign") && (
            <select
              className="select"
              value={uploadDept}
              onChange={(e) => setUploadDept(e.target.value)}
              onClick={() => {
                if (depts.length === 0) {
                  fetch("/api/documents/depts", { headers: { Authorization: `Bearer ${user.token}` } })
                    .then((r) => r.json())
                    .then(setDepts)
                    .catch(() => {});
                }
              }}
              title="选择文档归属部门（留空=公开）"
            >
              <option value="">公开（所有人可见）</option>
              {depts.map((d) => (
                <option key={d.dept_id} value={d.dept_id}>归部门：{d.name}</option>
              ))}
            </select>
          )}
          <button className="btn btn-primary btn-sm btn-block" onClick={newChat} title="新对话">
            <span>🆕</span>{" "}<span className="btn-label">新对话</span>
          </button>
          <input ref={fileRef} type="file" hidden accept=".pdf,.docx,.xlsx,.pptx,.txt,.md,.csv,.png,.jpg,.jpeg,.bmp,.tif,.tiff,.webp"
            onChange={(e) => { if (e.target.files?.[0]) upload(e.target.files[0]); e.target.value = ""; }} />
          {uploadHint && <div className="upload-hint">{uploadHint}</div>}
        </div>

        <div className="side-scroll">
          <section className="side-section">
            <div className="side-section-head">会话（{convs.length}）</div>
            <div className="conv-list">
              {convs.map((c) => (
                <div key={c.id} className={`conv-item${c.id === currentId ? " active" : ""}`} onClick={() => setCurrentId(c.id)}>
                  <span className="conv-title">{c.title}</span>
                  <button className="conv-del" onClick={(e) => { e.stopPropagation(); deleteConv(c.id, c.title); }} title="删除会话">✕</button>
                </div>
              ))}
            </div>
          </section>

          <section className="side-section">
            <div className="side-section-head">文档库（{docs.length}）</div>
            {docs.length === 0 && <div className="side-empty">暂无文档，请先上传</div>}
            <div className="doc-list">
              {docs.map((d) => (
                <div key={d.doc_id} className="doc-item">
                  <span className={`status-dot ${d.status}`} />
                  <span className="doc-name" title={d.error ? `${d.filename}\n失败原因：${d.error}` : d.filename}>
                    {d.filename} · {STATUS_MAP[d.status] || d.status}
                    {d.status === "ready" && d.chunk_count > 0 && <span className="doc-chunks">({d.chunk_count}块)</span>}
                    {d.status === "failed" && d.error && <span className="doc-error" title={d.error}>（{d.error.slice(0, 24)}…）</span>}
                  </span>
                  <span className="doc-actions">
                    <button
                      className="doc-act"
                      onClick={() => setDocPreview({ doc_id: d.doc_id, filename: d.filename })}
                      title="预览"
                      aria-label="预览"
                      disabled={d.status !== "ready"}
                    >
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <path d="M2.4 12S6 5.9 12 5.9 21.6 12 21.6 12 18 18.1 12 18.1 2.4 12 2.4 12z" />
                        <circle cx="12" cy="12" r="2.8" />
                      </svg>
                    </button>
                    {can("doc:download") && (
                      <button
                        className="doc-act"
                        onClick={() => downloadOriginal(d.doc_id, d.filename, user.token)}
                        title="下载原文件"
                        aria-label="下载原文件"
                      >
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                          strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                          <path d="M12 3.4v11" />
                          <path d="M7.6 10.4 12 14.8l4.4-4.4" />
                          <path d="M4.4 19.6h15.2" />
                        </svg>
                      </button>
                    )}
                  </span>
                  {can("doc:delete") && (
                    <button className="doc-del" onClick={() => deleteDoc(d.doc_id, d.filename)} title="删除">✕</button>
                  )}
                </div>
              ))}
            </div>
          </section>
        </div>
      </aside>

      {view === "chat" ? (
        <main className="main">
          <header className="chat-header">
            <div className="chat-head-main">
              <h2 className="chat-title">企业知识库问答</h2>
              <div className="chat-meta">
                {docs.some((d) => d.status === "ready") ? `${docs.filter((d) => d.status === "ready").length} 份文档可用` : "知识库为空"}
              </div>
            </div>
            <div className="chat-head-actions">
              <button
                className="icon-btn"
                onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
                title="切换主题"
                aria-label="切换主题"
              >
                {theme === "dark" ? (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                    strokeLinecap="round" aria-hidden="true">
                    <circle cx="12" cy="12" r="4.2" />
                    <path d="M12 2.6v2.2M12 19.2v2.2M2.6 12h2.2M19.2 12h2.2M5.4 5.4l1.6 1.6M17 17l1.6 1.6M18.6 5.4L17 7M7 17l-1.6 1.6" />
                  </svg>
                ) : (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9"
                    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                    <path d="M20.4 14.9A8.7 8.7 0 1 1 9.1 3.6a6.9 6.9 0 0 0 11.3 11.3z" />
                  </svg>
                )}
              </button>
            </div>
          </header>
          <div className="messages">
            {msgs.length === 0 && (
              <div className="empty-state">
                <div className="es-icon">📚</div>
                <p>上传文档后，在此输入问题开始问答</p>
              </div>
            )}
            {msgs.map((m, i) => (
              <div key={i} className={`msg ${m.role}`}>
                {m.text || "思考中…"}
                {m.attachments && m.attachments.length > 0 && (
                  <div className="msg-attach-row">
                    {m.attachments.map((n, k) => (
                      <span key={k} className="msg-attach">📎 {n}</span>
                    ))}
                  </div>
                )}
                {m.role === "bot" && m.attachNotes && m.attachNotes.length > 0 && (
                  <div className="msg-notes">
                    {m.attachNotes.map((a, k) => (
                      <div key={k} className={`note-row${a.ok ? "" : " fail"}`}>
                        {a.ok
                          ? `📎 ${a.name}：已解析 ${a.chunks} 块${a.truncated ? "（按相关性截断）" : ""}`
                          : `⚠️ ${a.name}：${a.error || "解析失败"}`}
                      </div>
                    ))}
                  </div>
                )}
                {m.role === "bot" && m.confidence !== undefined && m.text && (
                  <div className={`confidence ${m.confidence >= 0.3 ? "ok" : "warn"}`}>
                    置信度 {Math.round((m.confidence || 0) * 100)}%
                    {(m.confidence || 0) < 0.2 && <span className="conf-hint">（资料可能不足）</span>}
                  </div>
                )}
                {m.sources && m.sources.length > 0 && (
                  <div className="sources">
                    <div className="sources-title">引用来源</div>
                    <div className="sources-chips">
                      {m.sources.map((s, j) => {
                        // 附件没有 doc_id，不弹 PDF 预览；用颜色与 📎 区分来源
                        const isAttach = s.kind === "attachment";
                        const isPdf = !!s.filename?.toLowerCase().endsWith(".pdf");
                        // 知识库引用都能点开：PDF 定位到页码+高亮，其余格式打开文档预览
                        const clickable = !isAttach && !!s.doc_id;
                        const openSource = () => {
                          if (!clickable) return;
                          if (isPdf) setPreview(s);
                          else setDocPreview({ doc_id: s.doc_id!, filename: s.filename || "文档" });
                        };
                        return (
                          <span key={j} title={isAttach ? "附件仅在本轮问答中可用，无法下载" : s.content}
                            onClick={openSource}
                            className={`cite-chip${clickable ? " link" : ""}${isAttach ? " attach" : ""}`}>
                            [{j + 1}] {s.filename}{s.page_no ? ` p.${s.page_no}` : ""}
                            {clickable ? (isPdf ? " 📄" : " 👁") : isAttach ? " 📎" : ""}
                          </span>
                        );
                      })}
                    </div>
                  </div>
                )}
                {m.role === "bot" && m.text && m.event_id && !busy && (
                  <div className="feedback">
                    {[
                      { value: 1, icon: "👍", label: "有帮助", dir: "fb-up" },
                      { value: -1, icon: "👎", label: "没帮助", dir: "fb-down" },
                    ].map((f) => {
                      const active = m.feedback === f.value;
                      return (
                        <button
                          key={f.value}
                          onClick={() => sendFeedback(m.event_id!, f.value)}
                          title={active ? `已标记：${f.label}` : f.label}
                          aria-pressed={active}
                          className={`fb-btn ${f.dir}${active ? " active" : ""}`}>
                          {f.icon}
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            ))}
            <div ref={msgEndRef} />
          </div>
          <div className="input-bar">
            <div className="attach-row">
              <button className="btn btn-sm" onClick={() => attachRef.current?.click()} disabled={busy}
                title="添加附件：图片 / Excel / CSV / PDF / Word / PPT，随本轮问题解析后参与回答">
                📎 添加附件
              </button>
              {pendingFiles.map((f, i) => (
                <span key={i} className="attach-chip">
                  {f.name}（{Math.max(1, Math.round(f.size / 1024))}KB）
                  <span className="chip-del" onClick={() => setPendingFiles((p) => p.filter((_, k) => k !== i))}>✕</span>
                </span>
              ))}
              {can("doc:upload") && (
                <label className="ingest-toggle">
                  <input type="checkbox" checked={saveToKb}
                    onChange={(e) => setSaveToKb(e.target.checked)} />
                  同时存入知识库
                </label>
              )}
              {pendingFiles.length === 0 && (
                <span className="attach-hint">可不加附件直接提问；附件默认只在本次问答中生效</span>
              )}
            </div>
            <div className="input-row">
              <textarea className="composer" value={input} onChange={(e) => setInput(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(); } }}
                placeholder="输入你的问题…（Enter 发送，Shift+Enter 换行）" rows={2} disabled={busy} />
              <button className="btn btn-primary send-btn" onClick={ask} disabled={busy || !input.trim()}>{busy ? "生成中…" : "发送"}</button>
            </div>
            <input ref={attachRef} type="file" hidden multiple
              accept=".pdf,.docx,.xlsx,.pptx,.txt,.md,.csv,.png,.jpg,.jpeg,.bmp,.tif,.tiff,.webp"
              onChange={(e) => {
                const picked = Array.from(e.target.files || []);
                if (picked.length) setPendingFiles((p) => [...p, ...picked].slice(0, 3));
                e.target.value = "";  // 清空，允许再次选择同一个文件
              }} />
          </div>
        </main>
      ) : (
        <AdminPanel user={user} />
      )}

      {preview && <PdfPreview source={preview} token={user.token} onClose={() => setPreview(null)} />}
      {docPreview && <DocPreviewModal doc={docPreview} token={user.token} onClose={() => setDocPreview(null)} />}
    </div>
  );
}

function AdminPanel({ user }: { user: any }) {
  const [health, setHealth] = useState<any>(null);
  const [logs, setLogs] = useState<any[]>([]);
  const [opLogs, setOpLogs] = useState<any[]>([]);

  useEffect(() => {
    const h = { Authorization: `Bearer ${user.token}` };
    fetch("/api/admin/health", { headers: h }).then((r) => r.json()).then(setHealth);
    fetch("/api/admin/audit", { headers: h }).then((r) => r.json()).then(setLogs);
    // 操作审计：登录/上传/删除/下载，含被拒绝的越权尝试
    fetch("/api/admin/audit-logs?limit=50", { headers: h }).then((r) => r.json()).then(setOpLogs);
  }, [user]);

  return (
    <main className="main admin">
      <h2 className="section-title">知识库健康度</h2>
      <div className="card">
        {health && (
          <div className="stats-grid">
            <div className="stat"><span className="stat-label">文档总量</span><b className="stat-value">{health.total_docs}</b></div>
            <div className="stat"><span className="stat-label">已就绪</span><b className="stat-value">{health.ready_docs}</b></div>
            <div className="stat"><span className="stat-label">解析失败</span><b className="stat-value">{health.failed_docs}</b></div>
            <div className="stat"><span className="stat-label">过期文档</span><b className="stat-value">{health.expired_docs}</b></div>
            <div className="stat"><span className="stat-label">零命中盲区</span><b className="stat-value">{health.blind_docs}</b></div>
            <div className="stat"><span className="stat-label">差评反馈</span><b className="stat-value">{health.bad_cases}</b></div>
            <div className="stat"><span className="stat-label">覆盖率</span><b className="stat-value">{health.coverage_rate}</b></div>
          </div>
        )}
      </div>
      <h2 className="section-title">问答审计日志（{logs.length}）</h2>
      <div className="card">
        {logs.length === 0 && <div className="empty-hint">暂无问答记录</div>}
        {logs.map((l) => (
          <div key={l.event_id} className="log-row">
            <div className="log-q">
              <span><b>Q:</b> {l.question}</span>
              <span className="log-time">{l.created_at}</span>
            </div>
            <div className="log-a">
              <b>A:</b> {l.answer}
              {l.feedback !== null && l.feedback !== undefined && (
                <span className="log-fb">{l.feedback === 1 ? "👍" : "👎"}</span>
              )}
            </div>
          </div>
        ))}
      </div>
      <h2 className="section-title">操作审计（{opLogs.length}）</h2>
      <div className="card">
        {opLogs.length === 0 && <div className="empty-hint">暂无操作记录</div>}
        {opLogs.map((l) => (
          <div key={l.id} className="oplog-row">
            <span className="oplog-time">{l.created_at}</span>
            <b className="oplog-actor">{l.actor || "-"}</b>
            <code className="oplog-action">{l.action}</code>
            <span className={`oplog-result ${l.result === "success" ? "ok" : "fail"}`}>{l.result}</span>
            {l.target_id && <span className="oplog-target">{l.target_type}:{l.target_id.slice(0, 8)}</span>}
            {l.detail && <div className="oplog-detail">{l.detail}</div>}
          </div>
        ))}
      </div>
    </main>
  );
}
