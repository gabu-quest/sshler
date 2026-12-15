<script setup lang="ts">
import { computed, onMounted } from "vue";

import { NAlert, NButton, NCard, NIcon, NSpace, useMessage } from "naive-ui";
import { PhFolderSimple, PhPushPinSimple, PhStar, PhTerminalWindow } from "@phosphor-icons/vue";

import { useI18n } from "@/i18n";
import { boxStatus } from "@/api/http";
import { failureText, errorText } from "@/api/apiError";
import type { ApiBox, BoxStatus } from "@/api/types";
import { useBootstrapStore } from "@/stores/bootstrap";
import { useBoxesStore } from "@/stores/boxes";
import { useFavoritesStore } from "@/stores/favorites";
import { getEmojiForBox } from "@/utils/emoji-favicon";

const bootstrapStore = useBootstrapStore();
const boxesStore = useBoxesStore();
const favoritesStore = useFavoritesStore();
const message = useMessage();
const { t } = useI18n();

const token = computed(() => bootstrapStore.token || bootstrapStore.payload?.token || null);

async function ensureBoxes() {
  if (!bootstrapStore.payload && !bootstrapStore.loading) {
    await bootstrapStore.bootstrap();
  }
  if (!boxesStore.items.length && !boxesStore.loading) {
    await boxesStore.load(token.value);
  }
  if (boxesStore.items.length) {
    favoritesStore.hydrateFromBoxes(boxesStore.items);
  }
}

function patchBox(name: string, patch: Partial<ApiBox>) {
  boxesStore.setBoxes(
    boxesStore.items.map((box) => (box.name === name ? { ...box, ...patch } : box)),
  );
}

async function togglePin(boxName: string) {
  const pinned = await favoritesStore.setPinned(boxName, token.value);
  if (favoritesStore.error) {
    message.error(favoritesStore.error);
    return;
  }
  patchBox(boxName, { pinned });
  message.success(pinned ? t('boxes.pinned') : t('boxes.unpinned'));
}

async function toggleFavoritePath(boxName: string, path: string) {
  const desired = !favoritesStore.isFavorite(boxName, path);
  const nowFavorite = await favoritesStore.setFavorite(boxName, path, desired, token.value);
  if (favoritesStore.error) {
    message.error(favoritesStore.error);
    return;
  }
  const refreshed = await favoritesStore.loadBox(boxName, token.value);
  if (refreshed) {
    patchBox(boxName, {
      favorites: refreshed.favorites,
      pinned: refreshed.pinned,
    });
  } else {
    patchBox(boxName, { favorites: Array.from(favoritesStore.favoritesForBox(boxName).values()) });
  }
  message.success(nowFavorite ? t('boxes.favorited') : t('boxes.unfavorited'));
}

async function checkStatus(boxName: string) {
  let stat: BoxStatus;
  try {
    stat = await boxStatus(boxName, token.value);
  } catch (err) {
    message.error(errorText(err));
    return;
  }
  if (stat.status !== "online") {
    message.error(failureText(stat));
    return;
  }
  message.info(t('boxes.status_info', { status: stat.status, latency: String(stat.latency_ms || 0) }));
}

onMounted(async () => {
  await ensureBoxes();
});
</script>

<template>
  <div class="page">
    <header class="page-header">
      <div>
        <p class="eyebrow">{{ t('boxes.title') }}</p>
        <h1>{{ t('boxes.subtitle') }}</h1>
        <p class="text-muted">{{ t('boxes.description') }}</p>
      </div>
    </header>

    <div class="box-grid">
      <div v-for="box in boxesStore.items" :key="box.name" class="box-grid__item">
        <NCard class="surface-card" size="small">
          <div class="card-title">
            <NIcon size="16">
              <PhFolderSimple weight="duotone" />
            </NIcon>
            <span>{{ getEmojiForBox(box.name) }} {{ box.name }}</span>
          </div>
          <p class="text-muted small">{{ box.host }} • {{ box.transport }}</p>
          <p v-if="box.error" class="box-error small" data-testid="box-error">{{ box.error }}</p>
          <NSpace size="small" style="margin-bottom: 8px;">
            <NButton size="tiny" type="primary" @click="() => $router.push(`/files?box=${encodeURIComponent(box.name)}`)">
              <NIcon size="14"><PhFolderSimple weight="duotone" /></NIcon>
              {{ t('boxes.files') }}
            </NButton>
            <NButton size="tiny" type="primary" @click="() => $router.push(`/terminal?box=${encodeURIComponent(box.name)}`)">
              <NIcon size="14"><PhTerminalWindow weight="duotone" /></NIcon>
              {{ t('boxes.terminal') }}
            </NButton>
            <NButton size="tiny" @click="() => $router.push(`/multi-terminal?box=${encodeURIComponent(box.name)}`)">
              {{ t('boxes.multi') }}
            </NButton>
          </NSpace>
          <NSpace size="small">
            <NButton size="tiny" secondary @click="() => togglePin(box.name)">
              <NIcon size="14"><PhPushPinSimple weight="duotone" /></NIcon>
              {{ favoritesStore.isPinned(box.name) ? t('boxes.unpin') : t('boxes.pin') }}
            </NButton>
            <NButton size="tiny" secondary @click="() => toggleFavoritePath(box.name, box.default_dir || '/')">
              <NIcon size="14"><PhStar weight="duotone" /></NIcon>
              {{ favoritesStore.isFavorite(box.name, box.default_dir || '/') ? t('boxes.unfavorite') : t('boxes.favorite') }}
            </NButton>
            <NButton size="tiny" quaternary @click="() => checkStatus(box.name)">{{ t('common.status') }}</NButton>
          </NSpace>
        </NCard>
      </div>
    </div>

    <NAlert v-if="boxesStore.error" type="error" closable>{{ boxesStore.error }}</NAlert>
    <NAlert v-else-if="favoritesStore.error" type="error" closable>{{ favoritesStore.error }}</NAlert>
  </div>
</template>

<style scoped>
.box-error {
  color: var(--error);
  overflow-wrap: anywhere;
}
.page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.page-header {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.eyebrow {
  text-transform: uppercase;
  letter-spacing: 0.4px;
  font-size: 12px;
  margin: 0;
  color: var(--muted);
}
.box-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
}
@media (min-width: 640px) {
  .box-grid { grid-template-columns: repeat(2, 1fr); }
}
@media (min-width: 1024px) {
  .box-grid { grid-template-columns: repeat(3, 1fr); }
}
.box-grid__item { min-width: 0; }
.small {
  font-size: 12px;
}
</style>
