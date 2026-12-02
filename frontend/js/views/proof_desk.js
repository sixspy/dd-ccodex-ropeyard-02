const ViewProofDesk = {
  emits: ["msg"],
  data() {
    return {
      desk: null,
      reels: [],
      form: { test_code: "", reel_id: null, break_kn: 40, elongation_pct: 12, mode: "formal" },
    };
  },
  async mounted() {
    await this.reload();
  },
  computed: {
    gateMap() {
      const m = {};
      (this.desk?.reel_gates || []).forEach((g) => {
        m[g.reel_id] = g;
      });
      return m;
    },
    selectedGate() {
      if (this.form.reel_id == null) return null;
      return this.gateMap[this.form.reel_id] || null;
    },
    formalBlocked() {
      // 正式模式：未结批机次的卷盘一律禁正式（结批戳与检定号分窗）
      return this.form.mode === "formal" && !!this.selectedGate && !this.selectedGate.formal_writable;
    },
  },
  methods: {
    async reload() {
      try {
        this.desk = (await RopeApi.proofDesk()).data;
        this.reels = (await RopeApi.reels()).items || [];
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
    gateOf(reelId) {
      return this.gateMap[reelId] || null;
    },
    optionLabel(r) {
      const g = this.gateOf(r.id);
      if (!g) return `${r.reel_code} / 机次${r.run_id}`;
      if (g.has_formal) return `${r.reel_code} / 机次${r.run_id}（已有正式检定）`;
      return g.run_closed
        ? `${r.reel_code} / 机次${r.run_id}（已结批·可正式）`
        : `${r.reel_code} / 机次${r.run_id}（未结批·禁正式）`;
    },
    async create() {
      const g = this.selectedGate;
      if (this.form.mode === "formal" && g && !g.formal_writable) {
        this.$emit("msg", "机次未结批，禁止出具正式破断检定；请先在捻绳机次页结批，或改走影子草案");
        return;
      }
      try {
        await RopeApi.proofCreate({
          test_code: this.form.test_code,
          reel_id: Number(this.form.reel_id),
          break_kn: Number(this.form.break_kn),
          elongation_pct: Number(this.form.elongation_pct),
          mode: this.form.mode,
        });
        this.$emit("msg", "检定已提交");
        await this.reload();
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
    async promote(id) {
      try {
        await RopeApi.proofPromote(id);
        this.$emit("msg", "影子已升正");
        await this.reload();
      } catch (e) {
        this.$emit("msg", e.message);
      }
    },
  },
  template: `
  <div>
    <div class="panel">
      <h2>破断检台</h2>
      <p style="color:#9aadc2">正式路径须机次已结批（结批戳与检定号分窗）；未结批卷盘仅可落影子草案，升正时再校验结批。</p>
      <div class="row">
        <label>检定号<input v-model="form.test_code"/></label>
        <label>卷盘
          <select v-model="form.reel_id">
            <option :value="null">选择</option>
            <option v-for="r in reels" :key="r.id" :value="r.id">{{ optionLabel(r) }}</option>
          </select>
        </label>
        <label>破断kN<input type="number" step="0.1" v-model.number="form.break_kn"/></label>
        <label>伸长%<input type="number" step="0.1" v-model.number="form.elongation_pct"/></label>
        <label>模式
          <select v-model="form.mode"><option value="formal">正式</option><option value="shadow">影子</option></select>
        </label>
        <button class="btn" :disabled="formalBlocked" @click="create">提交</button>
      </div>
      <p v-if="formalBlocked" class="tag bad" style="margin-top:8px">
        未结批·禁正式：该卷盘所属机次尚未结批，正式合格章不得入正式检定区
      </p>
      <p v-else-if="selectedGate && selectedGate.has_formal" class="tag shadow" style="margin-top:8px">
        该卷盘已有正式检定，同卷盘只许一笔正式检
      </p>
    </div>
    <div class="panel" v-if="desk">
      <h2>正式检定</h2>
      <table>
        <thead><tr><th>号</th><th>卷盘</th><th>破断</th><th>伸长</th><th>等级</th></tr></thead>
        <tbody>
          <tr v-for="t in desk.formal" :key="t.id">
            <td>{{ t.test_code }}</td><td>{{ t.reel_id }}</td><td>{{ t.break_kn }}</td>
            <td>{{ t.elongation_pct }}</td>
            <td><span class="tag" :class="t.grade==='不合格'?'bad':'ok'">{{ t.grade }}</span></td>
          </tr>
          <tr v-if="!desk.formal.length"><td colspan="5" style="color:#9aadc2">正式检定区空白：未结批合格章不得进入</td></tr>
        </tbody>
      </table>
      <h2 style="margin-top:14px">影子草案</h2>
      <table>
        <thead><tr><th>号</th><th>卷盘</th><th>等级</th><th></th></tr></thead>
        <tbody>
          <tr v-for="t in desk.shadow" :key="t.id">
            <td>{{ t.test_code }}</td><td>{{ t.reel_id }}</td>
            <td><span class="tag shadow">{{ t.grade }}</span></td>
            <td><button class="btn secondary" @click="promote(t.id)">升正</button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>`,
};
