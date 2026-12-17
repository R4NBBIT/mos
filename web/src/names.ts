// 내가 정한 서버, 채널 이름(ㅁㅇㅅ 화면에서만, 디스코드와 다른 사람에게는 그대로).
// 계정 설정 names(ID → 이름)에 저장되고, 원래 이름은 이름을 고칠 때 입력칸 안내로만 보인다.
// 스레드와 포럼 글 이름은 바꾸지 않는다(사용자 결정).
import { useMemo } from "react";
import { useLook } from "./lookContext";
import type { ChannelInfo, Group, VoiceChannel } from "./types";

export type Names = Record<string, string>;

export const MAX_NAME = 40;
// 서버와 같은 규칙: 제어 문자와 글자 방향을 바꾸는 문자는 뺀다
const BAD_CHARS = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]/g;

/** 보낼 이름 다듬기(앞뒤와 겹친 공백, 금지 문자, 40자) */
export function tidyName(name: string): string {
  return name.replace(BAD_CHARS, " ").split(/\s+/).filter(Boolean).join(" ").slice(0, MAX_NAME);
}

/** 이름 표를 씌우기 전 원래 이름 */
export function originalName(item: { name: string; original_name?: string }): string {
  return item.original_name ?? item.name;
}

let current: Names = {};

/** 화면 밖(알림, 글자 바꾸기)에서 쓸 이름 표. App이 설정을 받을 때마다 맞춘다 */
export function setCurrentNames(names: Names | undefined): void {
  current = names ?? {};
}

/** 내가 이름을 바꾼 서버, 채널인지 */
export function hasCustomName(id: string | null | undefined): boolean {
  return Boolean(id && current[id]);
}

/** 지금 이름 표에서 이름 찾기(없으면 원래 이름) */
export function nameOf(id: string | null | undefined, original: string): string {
  return (id && current[id]) || original;
}

export function renameGroup<T extends Group>(group: T, names: Names): T {
  const name = names[group.id];
  return name ? { ...group, name, original_name: group.name } : group;
}

/** 채널 이름, 붙어 오는 서버 이름과 부모 채널 이름까지 */
export function renameChannel<T extends ChannelInfo>(channel: T, names: Names): T {
  const name = channel.kind === "thread" ? undefined : names[channel.id];
  const groupName = channel.group_name !== undefined ? names[channel.group_id] : undefined;
  const parentName = channel.parent_name !== undefined && channel.parent_id ? names[channel.parent_id] : undefined;
  if (!name && !groupName && !parentName) return channel;
  return {
    ...channel,
    ...(name ? { name, original_name: channel.name } : {}),
    ...(groupName ? { group_name: groupName } : {}),
    ...(parentName ? { parent_name: parentName } : {}),
  };
}

export function renameVoice<T extends VoiceChannel>(voice: T, names: Names): T {
  const name = names[voice.id];
  const groupName = names[voice.group_id];
  if (!name && !groupName) return voice;
  return {
    ...voice,
    ...(name ? { name, original_name: voice.name } : {}),
    ...(groupName ? { group_name: groupName } : {}),
  };
}

/** 메시지 안 #채널 멘션 이름표(ID → 이름) */
export function renameMentions(channels: Record<string, string>, names: Names): Record<string, string> {
  let changed = false;
  const result: Record<string, string> = {};
  for (const [id, name] of Object.entries(channels)) {
    result[id] = names[id] || name;
    if (result[id] !== name) changed = true;
  }
  return changed ? result : channels;
}

/** 화면에서 쓰는 이름 표와 고치기 */
export function useNames(): { names: Names; save: (id: string, name: string | null) => Promise<void> } {
  const { settings, save } = useLook();
  const names = settings.names ?? {};
  return useMemo(
    () => ({
      names,
      save: (id: string, name: string | null) => {
        const tidy = name === null ? "" : tidyName(name);
        return save({ names: { [id]: tidy || null } });
      },
    }),
    [names, save],
  );
}
