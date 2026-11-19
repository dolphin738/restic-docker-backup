<script setup lang="ts">
import {
  NAlert,
  NButton,
  NCard,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NSpace,
  NText,
  useMessage,
} from 'naive-ui'
import PasswordInput from '@/components/PasswordInput.vue'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { changePassword, fetchBootstrapPassword, fetchMe, login } from '@/api/auth'
import { hasCode, isAppError } from '@/api/http'
import { IconChevronRight, IconCopy, IconLock, IconUser } from '@/components/icons/icons'
import WizardStepper from '@/components/WizardStepper.vue'
import { useUiStore } from '@/stores/ui'
import { copyText } from '@/utils/clipboard'
import { countCharClasses } from '@/utils/passwordStrength'

const { t } = useI18n()
const router = useRouter()
const ui = useUiStore()

const message = useMessage()
ui.setMessageApi(message)
onUnmounted(() => ui.setMessageApi(null))

/** 1=查看并保存随机密码 2=设置新密码 3=完成 */
const step = ref(1)
const revealedPassword = ref('')
const shownFallback = ref('')
const submitting = ref(false)
const errorText = ref('')
const autoLoginFailed = ref(false)

const form = reactive({ oldPassword: '', newPassword: '', confirmPassword: '' })

/** 步骤定义（P20：WizardStepper 消费；description 承载原 n-step 的说明文案）。 */
const stepItems = computed(() => [
  { key: 1, title: t('bootstrap.step1Title'), description: t('bootstrap.step1Desc') },
  { key: 2, title: t('bootstrap.step2Title'), description: t('bootstrap.step2Desc') },
  { key: 3, title: t('bootstrap.step3Title'), description: t('bootstrap.step3Desc') },
])

function strengthOk(value: string): boolean {
  if (value.length < 10) {
    return false
  }
  // 类别口径统一走 utils/passwordStrength 的 countCharClasses（单一实现点）
  return countCharClasses(value) >= 2
}

function errorTextOf(error: unknown): string {
  if (!isAppError(error)) {
    return t('errors.UNKNOWN')
  }
  const key = `errors.${error.code}`
  const translated = t(key)
  return translated === key ? error.message : translated
}

onMounted(async () => {
  try {
    revealedPassword.value = (await fetchBootstrapPassword()).password
    form.oldPassword = revealedPassword.value
  } catch (error) {
    if (hasCode(error, 'BOOTSTRAP_SHOWN')) {
      shownFallback.value = errorTextOf(error)
      return
    }
    errorText.value = errorTextOf(error)
  }
})

async function copyPassword(): Promise<void> {
  const password = revealedPassword.value
  if (!password) {
    return
  }
  // 统一走全站剪贴板实现：非安全上下文（http://LAN-IP）自动降级 execCommand。
  // 成败都给可见反馈——旧实现空 catch 静默，用户以为按钮没绑定事件。
  // S3：提示文案只含 i18n key 对应的静态文本，绝不把密码拼进提示或日志。
  const copied = await copyText(password)
  ui.notify(copied ? 'success' : 'error', copied ? t('common.copied') : t('common.copyFailed'))
}

function goChangePassword(): void {
  if (!form.oldPassword) {
    form.oldPassword = revealedPassword.value
  }
  step.value = 2
}

async function submitChange(): Promise<void> {
  errorText.value = ''
  if (form.newPassword !== form.confirmPassword) {
    errorText.value = t('bootstrap.passwordMismatch')
    return
  }
  if (!strengthOk(form.newPassword)) {
    errorText.value = t('bootstrap.passwordRule')
    return
  }
  submitting.value = true
  try {
    await changePassword(form.oldPassword, form.newPassword)
    step.value = 3
    await autoLogin(form.newPassword)
  } catch (error) {
    errorText.value = errorTextOf(error)
  } finally {
    submitting.value = false
  }
}

/** 改密后用新密码直接登录并进入仪表盘（首启场景后端不自动下发会话）。 */
async function autoLogin(newPassword: string): Promise<void> {
  try {
    await login(newPassword)
    ui.setMe(await fetchMe())
    await router.replace('/')
  } catch {
    autoLoginFailed.value = true
  }
}
</script>

<template>
  <div class="bootstrap">
    <n-card class="bootstrap__card" :title="t('bootstrap.title')" size="large">
      <!-- P20：统一走 WizardStepper（与恢复向导同款序号徽标 + 文案）；
           原 n-steps 的 description 由组件的 description 字段承载，信息不丢。 -->
      <WizardStepper :steps="stepItems" :current="step" :aria-label="t('bootstrap.title')" />

      <n-space vertical :size="12" class="bootstrap__body">
        <!-- 步骤 1：一次性随机密码 -->
        <template v-if="step === 1">
          <n-alert v-if="shownFallback" type="warning" :title="t('bootstrap.shownFallbackTitle')">
            {{ shownFallback }}
          </n-alert>
          <template v-else-if="revealedPassword">
            <n-alert type="warning" :show-icon="false">{{ t('bootstrap.onceWarning') }}</n-alert>
            <n-input :value="revealedPassword" readonly />
            <n-space>
              <n-button size="small" secondary @click="copyPassword">
                <template #icon>
                  <n-icon :size="16"><IconCopy /></n-icon>
                </template>
                {{ t('bootstrap.copyPassword') }}
              </n-button>
              <n-button size="small" type="primary" @click="goChangePassword">
                <template #icon>
                  <n-icon :size="16"><IconChevronRight /></n-icon>
                </template>
                {{ t('bootstrap.step1Next') }}
              </n-button>
            </n-space>
          </template>
        </template>

        <!-- 步骤 2：强制改密 -->
        <n-form v-else-if="step === 2" @submit.prevent="submitChange">
          <n-alert v-if="errorText" type="error" :show-icon="false">{{ errorText }}</n-alert>
          <n-form-item :label="t('bootstrap.oldPassword')">
            <PasswordInput v-model="form.oldPassword" width="100%" />
          </n-form-item>
          <n-form-item :label="t('bootstrap.newPassword')">
            <PasswordInput v-model="form.newPassword" width="100%" />
          </n-form-item>
          <n-form-item :label="t('bootstrap.confirmPassword')">
            <PasswordInput v-model="form.confirmPassword" width="100%" />
          </n-form-item>
          <n-text depth="3">{{ t('bootstrap.passwordRule') }}</n-text>
          <n-button
            type="primary"
            block
            attr-type="submit"
            class="bootstrap__submit"
            :loading="submitting"
          >
            <template #icon>
              <n-icon :size="16"><IconLock /></n-icon>
            </template>
            {{ submitting ? t('bootstrap.submitting') : t('bootstrap.submit') }}
          </n-button>
        </n-form>

        <!-- 步骤 3：完成 -->
        <template v-else>
          <n-alert v-if="autoLoginFailed" type="warning" :show-icon="false">
            {{ t('bootstrap.step3Manual') }}
          </n-alert>
          <router-link v-if="autoLoginFailed" :to="{ name: 'login' }">
            <n-button type="primary">
              <template #icon>
                <n-icon :size="16"><IconUser /></n-icon>
              </template>
              {{ t('bootstrap.goLogin') }}
            </n-button>
          </router-link>
          <n-text v-else depth="3">{{ t('bootstrap.step3Desc') }}</n-text>
        </template>
      </n-space>
    </n-card>
  </div>
</template>

<style scoped>
.bootstrap {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 100vh;
  padding: 24px;
}

.bootstrap__card {
  width: 100%;
  max-width: 640px;
}

.bootstrap__body {
  margin-top: 24px;
}

.bootstrap__submit {
  margin-top: 12px;
}
</style>
