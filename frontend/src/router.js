import { createRouter, createWebHashHistory } from 'vue-router'

import HomeView from './views/HomeView.vue'
import ReaderView from './views/ReaderView.vue'
import SearchView from './views/SearchView.vue'
import DiseasesView from './views/DiseasesView.vue'
import DiseaseView from './views/DiseaseView.vue'
import OntologyView from './views/OntologyView.vue'
import VectorView from './views/VectorView.vue'
import HybridView from './views/HybridView.vue'

const routes = [
  { path: '/', name: 'home', component: HomeView },
  { path: '/source/:id', name: 'reader', component: ReaderView, props: true },
  { path: '/search', name: 'search', component: SearchView },
  { path: '/diseases', name: 'diseases', component: DiseasesView },
  { path: '/diseases/:id', name: 'disease', component: DiseaseView, props: true },
  { path: '/ontology', name: 'ontology', component: OntologyView },
  { path: '/vector', name: 'vector', component: VectorView },
  { path: '/hybrid', name: 'hybrid', component: HybridView },
]

export const router = createRouter({
  history: createWebHashHistory(),
  routes,
  scrollBehavior() {
    return { top: 0 }
  },
})
