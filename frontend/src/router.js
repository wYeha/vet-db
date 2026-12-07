import { createRouter, createWebHashHistory } from 'vue-router'

import HomeView from './views/HomeView.vue'
import ReaderView from './views/ReaderView.vue'
import DiseasesView from './views/DiseasesView.vue'
import DiseaseView from './views/DiseaseView.vue'
import HybridView from './views/HybridView.vue'
import EvaluationView from './views/EvaluationView.vue'
import ApiView from './views/ApiView.vue'

const redirectToHybrid = (to) => ({ name: 'hybrid', query: to.query })

const routes = [
  { path: '/', name: 'home', component: HomeView },
  { path: '/source/:id', name: 'reader', component: ReaderView, props: true },
  { path: '/search', name: 'search', redirect: redirectToHybrid },
  { path: '/diseases', name: 'diseases', component: DiseasesView },
  { path: '/diseases/:id', name: 'disease', component: DiseaseView, props: true },
  { path: '/ontology', name: 'ontology', redirect: redirectToHybrid },
  { path: '/vector', name: 'vector', redirect: redirectToHybrid },
  { path: '/hybrid', name: 'hybrid', component: HybridView },
  { path: '/evaluations', name: 'evaluations', component: EvaluationView },
  { path: '/api', name: 'api', component: ApiView },
]

export const router = createRouter({
  history: createWebHashHistory(),
  routes,
  scrollBehavior() {
    return { top: 0 }
  },
})
