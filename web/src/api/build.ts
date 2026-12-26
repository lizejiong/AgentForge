import { apiFetch } from "./client";

export interface BuildProfile {
  tools: Record<string, string>;
  install: string[][];
  build: string[] | null;
  lint: string[] | null;
  self_check: string[] | null;
  test: string[] | null;
  test_report: {format:string; output_path:string|null};
}
export interface BuildInfo {
  inventory: Record<string,string[]>;
  manual: boolean;
  commit: string;
  profile: BuildProfile;
  delivery: string;
}
export type Check = {checks: string[]; versions: Record<string,string>};
export function buildApi(project: string, repo: string) {
  const url = `/api/business-projects/${encodeURIComponent(project)}/repositories/${encodeURIComponent(repo)}/build-profile`;
  return {
    get: () => apiFetch<BuildInfo>(url),
    check: (profile: BuildProfile) => apiFetch<Check>(url,{method:"POST",body:JSON.stringify(profile)}),
    save: (profile: BuildProfile|null, info:BuildInfo) => apiFetch<Check>(url,{method:"PUT",
      body:JSON.stringify({profile,commit:info.commit,previous:info.manual?info.profile:null})}),
  };
}
