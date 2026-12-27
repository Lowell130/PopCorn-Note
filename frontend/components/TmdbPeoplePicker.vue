<template>
  <div class="space-y-3 text-left">
    <div v-if="people.length" class="flex flex-wrap gap-2">
      <button v-for="p in people" :key="p.role + p.id"
        class="rounded-full bg-purple-500/15 border border-purple-400/30 text-purple-200 text-xs px-3 py-2 hover:bg-purple-500/30"
        :aria-label="'Rimuovi ' + p.name" @click="emit('update:people', people.filter(item => item !== p))">
        {{ p.role === 'actor' ? 'Cast' : 'Regia' }} · {{ p.name }} ×
      </button>
    </div>
    <p v-if="full" class="text-xs text-gray-400">Puoi combinare fino a quattro attori e un regista.</p>
    <form v-else class="flex gap-2" @submit.prevent="search">
      <input v-model="query" type="search" maxlength="100" minlength="2" required
        :placeholder="role === 'actor' ? 'Cerca un attore o un’attrice' : 'Cerca un regista o una regista'"
        class="min-w-0 flex-1 bg-white/5 border border-white/10 rounded-xl px-3 py-2 text-sm text-white focus:border-purple-400"/>
      <button class="px-4 py-2 rounded-xl text-sm font-bold text-purple-200 bg-purple-500/20">Cerca</button>
    </form>
    <div aria-live="polite" class="text-xs text-gray-400">
      <span v-if="pending">Cerco su TMDB…</span>
      <span v-else-if="failed">Ricerca non disponibile. Riprova.</span>
      <span v-else-if="matches && !matches.length">Nessuna persona trovata.</span>
      <span v-else-if="!matches && !people.length">Seleziona un nome per vedere i film. Puoi combinare cast e regia.</span>
    </div>
    <div v-if="matches?.length" class="max-h-64 overflow-y-auto rounded-xl border border-white/10 divide-y divide-white/5">
      <button v-for="p in matches" :key="p.id" @click="choose(p)"
        class="flex w-full items-center gap-3 p-2 text-left hover:bg-purple-500/15 focus:bg-purple-500/15">
        <img v-if="p.photo" :src="p.photo" alt="" class="w-10 h-12 rounded-lg object-cover" loading="lazy">
        <span v-else class="grid place-items-center w-10 h-12 rounded-lg bg-white/10">{{ p.name[0] }}</span>
        <span class="min-w-0">
          <strong class="block text-sm text-white">{{ p.name }}</strong>
          <span class="block truncate text-xs text-gray-400">{{ p.known.filter(Boolean).join(' · ') || 'TMDB #' + p.id }}</span>
        </span>
      </button>
    </div>
  </div>
</template>

<script setup>
const props = defineProps({ role: String, people: Array })
const emit = defineEmits(['update:people'])
const { apiFetch } = useApi()
const query = ref('')
const matches = ref(null)
const pending = ref(false)
const failed = ref(false)
const full = computed(() => props.role === 'actor' && props.people.filter(p => p.role === 'actor').length >= 4)
let timer, controller

function cancel() {
  clearTimeout(timer)
  controller?.abort()
  pending.value = false
  failed.value = false
  matches.value = null
}

onBeforeUnmount(cancel)
watch(() => props.role, () => { query.value = '' })
watch(query, value => {
  cancel()
  if (value.trim().length >= 2) timer = setTimeout(search, 300)
})

async function search() {
  cancel()
  const q = query.value.trim()
  if (q.length < 2) return
  controller = new AbortController()
  const { signal } = controller
  pending.value = true
  try {
    const data = await apiFetch('/tmdb/people', { query: { q }, signal })
    if (!signal.aborted) matches.value = data
  } catch {
    if (!signal.aborted) failed.value = true
  } finally {
    if (!signal.aborted) pending.value = false
  }
}

function choose(person) {
  const role = props.role
  const rest = props.people.filter(p => p.role !== role || (role === 'actor' && p.id !== person.id))
  emit('update:people', [...rest, { ...person, role }])
  query.value = ''
}
</script>
