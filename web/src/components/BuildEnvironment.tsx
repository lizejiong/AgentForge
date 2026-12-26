import { useEffect, useState } from "react";
import { buildApi, type BuildInfo, type BuildProfile, type Check } from "../api/build";
import { CommandInput, formatCommandArgs, parseCommandArgs } from "./CommandInput";
import { Drawer } from "./Drawer";

const toolNames: Record<string,string> = { jdk:"JDK", node:"Node.js（含 npm）", maven:"Maven", gradle:"Gradle", pnpm:"pnpm", yarn:"Yarn" };
const fields = {build:"构建", lint:"静态检查", self_check:"开发自检", test:"自动测试"};
const keys = Object.keys(fields) as (keyof typeof fields)[];
const jsLaunchers: Record<string,string> = {npm:"npx --no-install", pnpm:"pnpm exec", yarn:"yarn"};
const templates: Record<string,string[]> = {
  "Maven":["","mvn -DskipTests compile","mvn test"],
  "Maven Wrapper":["","./mvnw -DskipTests compile","./mvnw test"],
  "Gradle Wrapper":["","./gradlew assemble","./gradlew test"],
  npm:["npm ci","npm run build","npm test"],
  pnpm:["pnpm install --frozen-lockfile","pnpm run build","pnpm test"],
  Yarn:["yarn install","yarn build","yarn test"],
  Python:["","","python -m pytest"], Go:["","go build ./...","go test ./..."],
};

export function BuildEnvironment({project,repo,close,refresh}: {
  project:string; repo:string; close:()=>void; refresh:()=>Promise<void>;
}) {
  const [info,setInfo]=useState<BuildInfo>();
  const [tools,setTools]=useState<Record<string,string>>({});
  const [commands,setCommands]=useState<Record<string,string>>({});
  const [format,setFormat]=useState("auto");
  const [path,setPath]=useState("");
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [result,setResult]=useState<Check>();
  const api=buildApi(project,repo);
  useEffect(()=>{
    let mounted=true;
    void buildApi(project,repo).get().then(data=>{
      if(!mounted) return;
      const v=data.profile;
      const values:Record<string,string>={install:v.install.map(formatCommandArgs).join("\n")};
      for(const k of keys) values[k]=formatCommandArgs(v[k]||[]);
      setCommands(values);setTools(v.tools);setInfo(data);
      setFormat(v.test_report.format);setPath(v.test_report.output_path||"");
    }).catch(e=>setError(e.message));
    return ()=>{mounted=false;};
  },[project,repo]);
  const packageManager = /^(npm|pnpm|yarn)\s+(?:run\s+)?test(?:\s|$)/.exec(commands.test?.trim() || "")?.[1];
  function useRunner(test: string) {
    if (!packageManager) return;
    setCommands({...commands, test: `${jsLaunchers[packageManager]} ${test}`});
    setFormat("auto");
    setPath("");
    setResult(undefined);
    setError("");
  }
  function profile():BuildProfile {
    const argv=(key:string)=>commands[key]?.trim()?parseCommandArgs(commands[key]):null;
    return {tools, install:commands.install.split("\n").filter(s=>s.trim()).map(parseCommandArgs),
      build:argv("build"),test:argv("test"),lint:argv("lint"),self_check:argv("self_check"),
      test_report:{format,output_path:path.trim()||null}};
  }
  async function submit(action:"check"|"save"|"reset"){
    if(!info||busy)return;
    if(action==="reset"&&!window.confirm("恢复仓库配置和自动探测？已建需求保留原配置。"))return;
    setError("");setBusy(true);
    try {
      if(action==="check") setResult(await api.check(profile()));
      else {await api.save(action==="reset"?null:profile(),info);await refresh();close();}
    }catch(e){setError((e as Error).message);}
    finally{setBusy(false);}
  }
  return <Drawer open title={`构建环境 · ${repo}`} onClose={()=>{if(!busy)close();}}
    subtitle={info?`${info.manual?"手动配置":"仓库配置与探测建议"} · ${info.commit.slice(0,12)} · 仅影响新建需求和修订`:"加载构建配置"}
    footer={<div className="inline-actions">
      {info?.manual&&<button className="ghost" disabled={busy} onClick={()=>void submit("reset")}>恢复继承</button>}
      <button className="secondary" disabled={!info||busy} onClick={()=>void submit("check")}>检查环境</button>
      <button className="primary" disabled={!info||busy} onClick={()=>void submit("save")}>{busy?"处理中…":"保存配置"}</button>
    </div>}>
    {error&&<p role="alert" className="notice danger">{error}</p>}
    {info&&<fieldset className="form-stack build-fields" disabled={busy} onChange={()=>setResult(undefined)}>
      <p className="muted">{info.delivery}</p>
      <h3>预装工具</h3>
      <div className="req-input-grid">{Object.entries(toolNames).map(([k,title])=>{
        const choices=info.inventory[k]||[];
        return <label className="field-label" key={k}>{title}
          <select value={tools[k]||""} onChange={e=>{
            const value=e.target.value;const next={...tools};if(value)next[k]=value;else delete next[k];setTools(next);
          }}>
            <option value="">系统环境</option>
            {tools[k]&&!choices.includes(tools[k])&&<option value={tools[k]}>{tools[k]}（缺失）</option>}
            {choices.map(id=><option key={id}>{id}</option>)}
          </select></label>;
      })}</div>
      <span className="field-hint">系统环境跟随服务器。需要固定版本时，选择管理员预装的工具。</span>
      <label className="field-label">命令模板
        <select value="" onChange={e=>{
          const template=templates[e.target.value];
          if(template){
            const [install,build,test]=template;
            setCommands({install,build,test,self_check:"",lint:""});
            const report = test.startsWith("gradle") || test.startsWith("./gradle")
              ? "build/test-results/test/TEST-*.xml"
              : test.startsWith("mvn") || test.startsWith("./mvn") ? "target/surefire-reports/TEST-*.xml" : "";
            setFormat(report?"junit":"auto");
            setPath(report);
          }
        }}>
          <option value="">选择模板替换下方命令，或直接编辑</option>
          {Object.keys(templates).map(t=><option key={t}>{t}</option>)}
        </select></label>
      <label className="field-label">安装依赖（每行一条，留空跳过）<textarea rows={2} value={commands.install} onChange={e=>setCommands({...commands,install:e.target.value})}/></label>
      <div className="req-input-grid">{keys.map(k=><label key={k} className="field-label">{fields[k]}
        <CommandInput value={commands[k]} onChange={v=>setCommands({...commands,[k]:v})} placeholder={k==="self_check"?"留空复用测试命令":"留空跳过"}/>
      </label>)}</div>
      {packageManager && format === "auto" && <div className="notice warning">
        <strong>请选择测试报告来源</strong>
        <p>保留项目 test 脚本时，请在下方选择脚本实际生成的报告格式并填写路径。也可直接运行已安装的测试框架，系统会收集临时报告，跳过项目脚本的额外步骤。</p>
        <div className="inline-actions">
          <button type="button" className="secondary compact" onClick={()=>useRunner("vitest run")}>直接运行 Vitest</button>
          <button type="button" className="secondary compact" onClick={()=>useRunner("jest --ci")}>直接运行 Jest</button>
        </div>
      </div>}
      {format === "raw_output" && <span className="notice warning">仅日志可用于诊断，无法通过自动验收。</span>}
      <span className="field-hint">命令按参数数组执行，不展开 Shell 语法。禁止填写凭据。手动配置不自动复制环境文件或链接依赖目录。</span>
      <div className="req-input-grid">
        <label className="field-label">报告格式<select value={format} onChange={e=>{setFormat(e.target.value);setPath("");}}>
          <option value="auto">自动识别直接测试命令</option><option value="junit">JUnit XML</option>
          <option value="jest_json">Jest JSON</option><option value="go_json">Go JSON</option>
          <option value="raw_output">仅日志（无结构化证据）</option>
        </select></label>
        {!["auto","raw_output"].includes(format)&&<label className="field-label">报告相对路径<input value={path} onChange={e=>setPath(e.target.value)} placeholder="target/surefire-reports/TEST-*.xml"/></label>}
      </div>
      {format==="auto" && /^(mvn|gradle|\.\/mvnw|\.\/gradlew)\s/.test(commands.test || "") &&
        <span className="field-hint">包装命令需显式配置报告。请让测试脚本生成报告并填写对应的格式和路径。</span>}
      {result&&<section role="status" className="form-stack"><strong>环境检查结果</strong>
        {Object.entries(result.versions).map(([k,v])=><code key={k}>{v.replace(/ sha256:[a-f0-9]+/g,"")}</code>)}
        {result.checks.map((c,i)=><span key={i}>{c}</span>)}
        <span className="field-hint">只检查工具版本和入口，未运行仓库脚本。测试通过以当次验收报告为准。</span>
      </section>}
    </fieldset>}
  </Drawer>;
}
