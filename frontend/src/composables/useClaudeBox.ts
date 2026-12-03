import { computed, type ComputedRef } from "vue";
import { useRoute } from "vue-router";

import { useAppStore } from "@/stores/app";

/** The box the Claude sessions page means when neither the address nor the rail names one. */
export const DEFAULT_CLAUDE_BOX = "local";

/** The box of the page: `?box=`, else the box the rail is on, else the machine itself. */
export function useClaudeBox(): ComputedRef<string> {
  const route = useRoute();
  const appStore = useAppStore();
  return computed(() => {
    const raw = route.query.box;
    const fromRoute = (Array.isArray(raw) ? raw[0] : raw) || "";
    return fromRoute || appStore.activeBox || DEFAULT_CLAUDE_BOX;
  });
}
