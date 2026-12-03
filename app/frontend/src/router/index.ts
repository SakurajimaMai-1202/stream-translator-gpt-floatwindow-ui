import { createRouter, createWebHistory } from 'vue-router';

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    {
      path: '/',
      component: () => import('../components/MainLayout.vue'),
      children: [
        {
          path: '',
          name: 'home',
          component: () => import('../views/HomeView.vue')
        },
        {
          path: 'file-srt',
          name: 'file-srt',
          component: () => import('../views/FileSrtView.vue')
        },
        {
          path: 'settings',
          name: 'settings',
          component: () => import('../views/SettingsView.vue')
        },
        {
          path: 'subtitle-style',
          name: 'subtitle-style',
          component: () => import('../views/SubtitleSettingsView.vue')
        },
        {
          path: 'local-translation',
          name: 'local-translation',
          component: () => import('../views/LocalTranslationView.vue')
        },
        { path: 'runtimes', name: 'runtimes', component: () => import('../views/RuntimeManagementView.vue') },
        { path: 'llm-models', redirect: '/local-translation' },
        { path: 'translation-models', redirect: '/local-translation' },
        {
          path: 'guide',
          name: 'guide',
          component: () => import('../views/GuideView.vue')
        }
      ]
    },
    {
      path: '/subtitle-settings',
      name: 'subtitle-settings',
      component: () => import('../views/SubtitleSettingsView.vue')
    },
    {
      path: '/subtitle',
      name: 'subtitle',
      component: () => import('../views/FloatingSubtitleView.vue')
    },
    {
      path: '/mobile',
      name: 'mobile-subtitle',
      component: () => import('../views/MobileSubtitleView.vue')
    },
    {
      path: '/desktop',
      name: 'desktop-subtitle',
      component: () => import('../views/DesktopSubtitleView.vue')
    }
  ]
});

router.beforeEach(to => {
  const tab = Array.isArray(to.query.tab) ? to.query.tab[0] : to.query.tab;
  if (to.path === '/settings' && tab === 'llama') return { path: '/local-translation', replace: true };
});

export default router;
