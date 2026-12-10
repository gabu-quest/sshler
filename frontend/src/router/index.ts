import { createRouter, createWebHistory } from "vue-router";

const router = createRouter({
  history: createWebHistory("/app/"),
  routes: [
    {
      path: "/",
      name: "overview",
      component: () => import("@/views/OverviewView.vue"),
      meta: {
        title: "Overview",
        description: "SSH server overview and quick actions",
      },
    },
    {
      path: "/boxes",
      name: "boxes",
      component: () => import("@/views/BoxesView.vue"),
      meta: {
        title: "Boxes",
        description: "Manage SSH server connections",
      },
    },
    {
      path: "/files",
      name: "files",
      component: () => import("@/views/FilesView.vue"),
      meta: {
        title: "Files",
        description: "Browse and manage remote files",
      },
    },
    {
      path: "/terminal",
      name: "terminal",
      component: () => import("@/views/TerminalView.vue"),
      meta: {
        title: "Terminal",
        description: "Access remote terminal sessions",
      },
    },
    {
      path: "/multi-terminal",
      name: "multi-terminal",
      component: () => import("@/views/MultiTerminalView.vue"),
      meta: {
        title: "Multi-Terminal",
        description: "Multiple terminal sessions in a grid",
      },
    },
    {
      path: "/progress",
      name: "progress",
      component: () => import("@/views/ProgressView.vue"),
      meta: {
        title: "Progress",
        description: "Manage global progress bar subscriptions",
      },
    },
    {
      path: "/artifacts",
      name: "artifacts",
      component: () => import("@/views/ArtifactsView.vue"),
      meta: {
        title: "Artifacts",
        description: "Register and open local HTML artifacts",
      },
    },
    {
      path: "/artifacts/:id",
      name: "artifact-detail",
      component: () => import("@/views/ArtifactsView.vue"),
      meta: {
        title: "Artifacts",
        description: "Open a registered local HTML artifact",
      },
    },
    {
      path: "/sessions",
      name: "sessions",
      component: () => import("@/views/SessionsView.vue"),
      meta: {
        title: "Sessions",
        description: "Resume Claude, Codex and agy sessions in a terminal",
      },
    },
    {
      path: "/claude",
      redirect: (to) => ({ path: "/sessions", query: { ...to.query, tool: "claude" } }),
    },
    {
      path: "/diff",
      name: "diff",
      component: () => import("@/views/DiffView.vue"),
      meta: {
        title: "Diff",
        description: "Compare files across boxes, repos, and refs",
      },
    },
    {
      path: "/diff/n/:id",
      name: "diff-share",
      component: () => import("@/views/DiffView.vue"),
      meta: {
        title: "Diff",
        description: "Shared diff notebook",
      },
    },
    {
      path: "/settings",
      name: "settings",
      component: () => import("@/views/SettingsView.vue"),
      meta: {
        title: "Settings",
        description: "Application preferences and configuration",
      },
    },
    {
      path: "/commander",
      name: "commander",
      component: () => import("@/views/CommanderView.vue"),
      meta: {
        title: "Commander",
        description: "Dual-pane file manager",
      },
    },
    {
      path: "/login",
      name: "login",
      component: () => import("@/views/LoginView.vue"),
      meta: {
        title: "Login",
        description: "Sign in to sshler",
        public: true, // No auth required for login page
      },
    },
    {
      path: "/:pathMatch(.*)*",
      name: "not-found",
      component: () => import("@/views/NotFoundView.vue"),
      meta: {
        title: "Page Not Found",
        description: "The requested page could not be found",
      },
    },
  ],
  scrollBehavior(to, _from, savedPosition) {
    // Restore scroll position when using browser back/forward
    if (savedPosition) {
      return savedPosition;
    }

    // Scroll to anchor if present
    if (to.hash) {
      return {
        el: to.hash,
        behavior: 'smooth',
      };
    }

    // Scroll to top for new routes
    return { top: 0 };
  },
});

// Navigation guards
router.beforeEach(async (to, _from, next) => {
  // Update document title
  const title = to.meta?.title as string;
  if (title) {
    document.title = `${title} - sshler`;
  } else {
    document.title = "sshler";
  }

  // Update meta description
  const description = to.meta?.description as string;
  if (description) {
    let metaDescription = document.querySelector('meta[name="description"]');
    if (!metaDescription) {
      metaDescription = document.createElement('meta');
      metaDescription.setAttribute('name', 'description');
      document.head.appendChild(metaDescription);
    }
    metaDescription.setAttribute('content', description);
  }

  // Authentication guard: the bootstrap says whether a password is set and whether
  // this page is signed in; it is asked when the page loads and again after it is
  // forgotten (sign-out), so a reload keeps a signed-in person signed in.
  const isPublicRoute = to.meta?.public === true;

  if (!isPublicRoute) {
    try {
      const { useBootstrapStore } = await import('@/stores/bootstrap');
      const bootstrapStore = useBootstrapStore();

      if (!bootstrapStore.payload) {
        await bootstrapStore.bootstrap();
      }

      if (bootstrapStore.authRequired) {
        if (!bootstrapStore.authenticated) {
          next({
            name: 'login',
            query: { redirect: to.fullPath }
          });
          return;
        }
        const { useAuthStore } = await import('@/stores/auth');
        const authStore = useAuthStore();
        // The signed-in user's name, once per page (the header and the settings show it).
        if (!authStore.isAuthenticated) {
          await authStore.loadUser();
        }
      }
    } catch (error) {
      console.error('Auth guard error:', error);
      // On error, allow navigation (fail open for better UX)
      // The API will reject the request if auth is actually required
    }
  }

  next();
});

// Handle navigation errors gracefully — especially stale chunk imports after deploys
router.onError((error) => {
  console.error('Router error:', error);

  const isChunkError =
    error.message.includes('Loading chunk') ||
    error.message.includes('Failed to fetch dynamically imported module') ||
    error.message.includes('Importing a module script failed') ||
    error.message.includes('error loading dynamically imported module');

  if (isChunkError) {
    window.location.reload();
  }
});

export default router;
