import { createRouter, createWebHistory } from 'vue-router'
import MainLayout from '../layouts/MainLayout.vue'

// 全部业务视图采用动态路由懒加载，避免首页一次性拉取 G6/ECharts/AiEditor/Office 预览重型包
const routes = [
  {
    path: '/',
    component: MainLayout,
    children: [
      {
        path: '',
        name: 'Dashboard',
        component: () => import('../views/Dashboard.vue'),
      },
      {
        path: 'settings',
        name: 'Settings',
        component: () => import('../views/Settings.vue'),
      },
      {
        path: 'video',
        name: 'Video',
        component: () => import('../views/Video.vue'),
      },
      {
        path: 'history',
        name: 'History',
        component: () => import('../views/History.vue'),
      },
      {
        path: 'tasks',
        name: 'TaskList',
        component: () => import('../views/TaskList.vue'),
      },
      {
        path: 'analytics',
        name: 'Analytics',
        component: () => import('../views/Analytics.vue'),
      },
      {
        path: 'ai-video-summary',
        name: 'AiVideoSummary',
        component: () => import('../views/AiVideoSummary.vue'),
      },
      {
        path: 'ai-file-summary',
        name: 'AiFileSummary',
        component: () => import('../views/AiFileSummary.vue'),
      },
      {
        path: 'category',
        name: 'Category',
        component: () => import('../views/CategoryManager.vue'),
      },
    ],
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

export default router
