import React, { useEffect, useState } from 'react';
import { api } from '../lib/api';

type Library = { tenant_id: number; revision: number; command_count: number; sync_status: string; source_hash?: string };
type Publication = { status: string; enabled: boolean };
type Preview = { openapi_count?: number; mcp_count?: number; revision: number; source_hash: string; command_count: number; diff: Record<'added' | 'updated' | 'removed' | 'unchanged', string[]> };
const endpoint = '/command-sets/system';
const message = (error: any) => error.response?.data?.detail || error.message || '请求失败';

export default function SystemCommandLibrary(): React.ReactElement {
    const [library, setLibrary] = useState<Library | null>(null);
    const [document, setDocument] = useState('');
    const [preview, setPreview] = useState<Preview | null>(null);
    const [publication, setPublication] = useState<Publication | null>(null);
    const [publicationError, setPublicationError] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');
    const [notice, setNotice] = useState('');

    useEffect(() => {
        let active = true;
        api.get<Library>(`${endpoint}/library`).then(response => {
            if (active) setLibrary(response.data);
        }).catch(err => { if (active) setError(message(err)); });
        api.get<Publication>(`${endpoint}/publication`).then(response => {
            if (active) setPublication(response.data);
        }).catch(() => { if (active) setPublicationError('DocIntel 发布状态暂不可用。'); });
        return () => { active = false; };
    }, []);

    const changeDocument = (text: string) => {
        setDocument(text);
        setPreview(null);
        setError('');
        setNotice('');
    };

    const readFile = async (file?: File) => {
        if (!file) return;
        setBusy(true);
        try { changeDocument(await file.text()); }
        catch { setError('文件读取失败，请重选文件或粘贴文字。'); }
        finally { setBusy(false); }
    };

    const showPreview = async () => {
        setBusy(true); setError(''); setNotice(''); setPreview(null);
        try { setPreview((await api.post<Preview>(`${endpoint}/openapi/preview`, { document })).data); }
        catch (err) { setError(message(err)); }
        finally { setBusy(false); }
    };

    const synchronize = async () => {
        const response = await api.post<Library>(`${endpoint}/sync`);
        setLibrary(response.data);
        try { setPublication((await api.get<Publication>(`${endpoint}/publication`)).data); setPublicationError(''); }
        catch { setPublicationError('DocIntel 发布状态暂不可用。'); }
        setNotice('系统命令库已同步至 DocIntel。');
    };

    const publish = async () => {
        if (!preview) return;
        setBusy(true); setError(''); setNotice('');
        try {
            const response = await api.post<Library>(`${endpoint}/openapi/apply`, {
                document, revision: preview.revision, source_hash: preview.source_hash,
            });
            setLibrary(response.data);
            setPreview(null);
            setNotice('命令库已保存，正在同步 DocIntel…');
            await synchronize();
        } catch (err: any) {
            setError(message(err));
            if (err.response?.status === 409) setPreview(null);
            try { setLibrary((await api.get<Library>(`${endpoint}/library`)).data); } catch { /* Keep the last confirmed state. */ }
        } finally { setBusy(false); }
    };

    const retrySync = async () => {
        setBusy(true); setError(''); setNotice('');
        try { await synchronize(); }
        catch (err) { setError(message(err)); }
        finally { setBusy(false); }
    };

    const toggleEnabled = async () => {
        if (!publication) return;
        setBusy(true); setError('');
        try { setPublication((await api.put<Publication>(`${endpoint}/enabled`, { enabled: !publication.enabled })).data); }
        catch (err) { setError(message(err)); }
        finally { setBusy(false); }
    };

    return <section className="p-6 max-w-5xl space-y-5">
        <h2 className="text-2xl font-semibold">系统命令库</h2>
        <p>系统租户 0 · 仅平台 root 可管理。此处更新基础命令知识；业务操作仍需目标租户的执行权限。</p>
        {error && <p role="alert" className="text-red-700">{error}</p>}
        {notice && <p role="status" className="text-blue-700">{notice}</p>}
        {!library && !error && <p>正在加载系统命令库…</p>}
        {library && <>
            <div className="rounded border bg-white p-4 space-y-2">
                <p>版本修订：{library.revision} · 命令数：{library.command_count} · 同步状态：{library.sync_status}</p>
                {library.revision === 0 && <p>尚未导入 OpenAPI。</p>}
                {publicationError && <p>{publicationError}</p>}
                {publication && <p>DocIntel 发布状态：{publication.status} · 系统能力：{publication.enabled ? '启用' : '停用'}</p>}
                <button className="border rounded px-3 py-2 mr-3" disabled={busy || !publication || publication.status === 'NOT_PUBLISHED'} onClick={toggleEnabled}>
                    {publication?.enabled ? '停用系统命令能力' : '启用系统命令能力'}
                </button>
                <button className="border rounded px-3 py-2" disabled={busy || library.revision === 0} onClick={retrySync}>重试 DocIntel 同步</button>
            </div>
            <p>导入时会同时收录当前 Membership MCP 工具；HTTP 与 MCP 使用同一发布版本。</p>
            <label className="block">上传 OpenAPI YAML / JSON
                <input className="block mt-2" aria-label="上传 OpenAPI" type="file" accept=".yaml,.yml,.json" disabled={busy} onChange={event => void readFile(event.target.files?.[0])} />
            </label>
            <label className="block">或粘贴 OpenAPI
                <textarea aria-label="OpenAPI 内容" className="block w-full border rounded p-3 mt-2 font-mono text-sm" rows={10} value={document} disabled={busy} onChange={event => changeDocument(event.target.value)} />
            </label>
            <button className="bg-blue-600 text-white rounded px-4 py-2" disabled={busy || !document.trim()} onClick={showPreview}>预览变更</button>
            {preview && <div className="border rounded bg-white p-4 space-y-3">
                <p>待发布命令数：{preview.command_count}。确认后将替换系统库当前版本，移除本次文档中已不存在的命令。</p>
                {preview.openapi_count != null && <p>OpenAPI：{preview.openapi_count} · MCP：{preview.mcp_count ?? 0}</p>}
                {(['added', 'updated', 'removed', 'unchanged'] as const).map((key, index) => <details key={key}>
                    <summary>{['新增', '修改', '删除', '不变'][index]}：{preview.diff[key].length}</summary>
                    <ul className="max-h-60 overflow-auto text-sm font-mono">{preview.diff[key].map(command => <li key={command}>{command}</li>)}</ul>
                </details>)}
                <button className="bg-blue-600 text-white rounded px-4 py-2" disabled={busy} onClick={publish}>确认发布并同步</button>
            </div>}
            {busy && <p role="status">正在处理，请等待；同步可能需要几分钟。</p>}
        </>}
    </section>;
}
