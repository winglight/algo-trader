import { ChangeEvent, FormEvent, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import clsx from 'clsx';
import { modelOpsClient } from '../../../services/api/client';
import styles from './TemplateManager.module.css';
import { RESOURCE_TEMPLATES_UPDATED_EVENT } from './templateEvents';

interface TemplateResources {
  cpu: number;
  memoryGb: number;
  gpu?: number | null;
}

interface ResourceTemplate {
  id: string;
  name: string;
  description?: string | null;
  resources: TemplateResources;
}

interface TemplateResponse {
  templates: ResourceTemplate[];
}

interface TemplateFormState {
  id: string;
  name: string;
  description: string;
  cpu: string;
  memoryGb: string;
  gpu: string;
}

const emptyForm: TemplateFormState = {
  id: '',
  name: '',
  description: '',
  cpu: '',
  memoryGb: '',
  gpu: ''
};

function normaliseNumber(value: string) {
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return Number.NaN;
  }
  return parsed;
}

async function fetchTemplates() {
  return modelOpsClient.get<TemplateResponse>('resources/templates');
}

function TemplateManager() {
  const [templates, setTemplates] = useState<ResourceTemplate[]>([]);
  const [formState, setFormState] = useState<TemplateFormState>(emptyForm);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  useEffect(() => {
    void loadTemplates();
  }, []);

  async function loadTemplates() {
    try {
      setLoading(true);
      const response = await fetchTemplates();
      setTemplates(response.templates ?? []);
      setError(null);
    } catch (cause) {
      console.warn('Unable to load resource templates', cause);
      setError('Unable to load templates. Please try again later.');
    } finally {
      setLoading(false);
    }
  }

  const protectedTemplateId = useMemo(() => {
    return templates.length > 0 ? templates[0].id : null;
  }, [templates]);

  function resetForm() {
    setFormState(emptyForm);
    setEditingId(null);
  }

  function handleNewTemplate() {
    setError(null);
    setStatus(null);
    resetForm();
  }

  function handleEdit(template: ResourceTemplate) {
    setEditingId(template.id);
    setFormState({
      id: template.id,
      name: template.name,
      description: template.description ?? '',
      cpu: String(template.resources.cpu ?? ''),
      memoryGb: String(template.resources.memoryGb ?? ''),
      gpu:
        typeof template.resources.gpu === 'number'
          ? String(template.resources.gpu)
          : ''
    });
    setError(null);
    setStatus(null);
  }

  async function handleDelete(template: ResourceTemplate) {
    if (submitting) {
      return;
    }
    setError(null);
    setStatus(null);
    setSubmitting(true);
    try {
      await modelOpsClient.delete(`resources/templates/${template.id}`);
      setStatus(`Deleted template “${template.name}”.`);
      window.dispatchEvent(new CustomEvent(RESOURCE_TEMPLATES_UPDATED_EVENT));
      await loadTemplates();
      if (editingId === template.id) {
        resetForm();
      }
    } catch (cause) {
      console.warn('Failed to delete template', cause);
      setError('Unable to delete template. It may be protected or unavailable.');
    } finally {
      setSubmitting(false);
    }
  }

  function handleChange(event: ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) {
    const { name, value } = event.target;
    setFormState((current) => ({ ...current, [name]: value }));
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) {
      return;
    }

    setError(null);
    setStatus(null);
    setSubmitting(true);

    try {
      const cpuValue = normaliseNumber(formState.cpu);
      const memoryValue = normaliseNumber(formState.memoryGb);
      const gpuValue = normaliseNumber(formState.gpu);

      if (cpuValue === null || Number.isNaN(cpuValue) || cpuValue < 1) {
        throw new Error('CPU cores must be a positive number.');
      }
      if (memoryValue === null || Number.isNaN(memoryValue) || memoryValue < 1) {
        throw new Error('Memory must be a positive number.');
      }
      if (gpuValue !== null && (Number.isNaN(gpuValue) || gpuValue < 0)) {
        throw new Error('GPU count must be zero or a positive number.');
      }

      const description = formState.description.trim();
      const templateName = formState.name.trim();
      if (!templateName) {
        throw new Error('Template name is required.');
      }

      const payload: Record<string, unknown> = {
        name: templateName,
        description: description ? description : null,
        resources: {
          cpu: Math.floor(cpuValue),
          memoryGb: Math.floor(memoryValue),
          gpu: gpuValue === null ? null : Math.floor(gpuValue)
        }
      };

      if (editingId) {
        await modelOpsClient.put(`resources/templates/${editingId}`, payload);
        setStatus(`Updated template “${templateName}”.`);
      } else {
        const identifier = formState.id.trim();
        if (!identifier) {
          throw new Error('Template identifier is required.');
        }
        payload.id = identifier;
        await modelOpsClient.post('resources/templates', payload);
        setStatus(`Created template “${templateName}”.`);
      }

      window.dispatchEvent(new CustomEvent(RESOURCE_TEMPLATES_UPDATED_EVENT));
      await loadTemplates();
      resetForm();
    } catch (cause) {
      if (cause instanceof Error) {
        setError(cause.message);
      } else {
        setError('Unable to save template. Please try again.');
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className={styles.container}>
      <section className={styles.header}>
        <h1>Resource template manager</h1>
        <p>Configure reusable compute templates for training and optimisation jobs.</p>
        <div className={styles.actions}>
          <button type="button" onClick={handleNewTemplate} disabled={submitting}>
            New template
          </button>
          <button type="button" onClick={() => void loadTemplates()} disabled={loading || submitting}>
            Refresh list
          </button>
          <Link to="/trend/jobs/new">Back to job wizard</Link>
        </div>
        {loading && <p className={styles.statusMessage}>Loading templates…</p>}
        {error && <p className={clsx(styles.statusMessage, styles.error)} role="alert">{error}</p>}
        {status && <p className={clsx(styles.statusMessage, styles.success)}>{status}</p>}
      </section>

      <section>
        <h2>Existing templates</h2>
        {templates.length === 0 ? (
          <p>No templates have been defined yet.</p>
        ) : (
          <table className={styles.table} aria-label="Existing resource templates">
            <thead>
              <tr>
                <th scope="col">ID</th>
                <th scope="col">Name</th>
                <th scope="col">Description</th>
                <th scope="col">CPU</th>
                <th scope="col">Memory (GB)</th>
                <th scope="col">GPU</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {templates.map((template) => {
                const isProtected = protectedTemplateId === template.id;
                return (
                  <tr key={template.id}>
                    <td>{template.id}</td>
                    <td>{template.name}</td>
                    <td>{template.description ?? '—'}</td>
                    <td>{template.resources.cpu}</td>
                    <td>{template.resources.memoryGb}</td>
                    <td>{template.resources.gpu ?? '—'}</td>
                    <td>
                      <div className={styles.buttonRow}>
                        <button type="button" onClick={() => handleEdit(template)} disabled={submitting}>
                          Edit
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleDelete(template)}
                          className={clsx(isProtected && styles.disabledAction)}
                          disabled={submitting || isProtected}
                        >
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </section>

      <section className={styles.formSection}>
        <h2>{editingId ? 'Edit template' : 'Create template'}</h2>
        <form onSubmit={handleSubmit} className={styles.fieldGroup}>
          <div className={styles.inlineFields}>
            <label>
              <span>Identifier</span>
              <input
                name="id"
                type="text"
                value={formState.id}
                onChange={handleChange}
                disabled={Boolean(editingId) || submitting}
                required={!editingId}
              />
            </label>
            <label>
              <span>Name</span>
              <input
                name="name"
                type="text"
                value={formState.name}
                onChange={handleChange}
                disabled={submitting}
                required
              />
            </label>
          </div>
          <label>
            <span>Description</span>
            <textarea
              name="description"
              value={formState.description}
              onChange={handleChange}
              disabled={submitting}
              rows={3}
            />
          </label>
          <div className={styles.inlineFields}>
            <label>
              <span>CPU cores</span>
              <input
                name="cpu"
                type="number"
                min={1}
                step={1}
                value={formState.cpu}
                onChange={handleChange}
                disabled={submitting}
                required
              />
            </label>
            <label>
              <span>Memory (GB)</span>
              <input
                name="memoryGb"
                type="number"
                min={1}
                step={1}
                value={formState.memoryGb}
                onChange={handleChange}
                disabled={submitting}
                required
              />
            </label>
            <label>
              <span>GPU devices</span>
              <input
                name="gpu"
                type="number"
                min={0}
                step={1}
                value={formState.gpu}
                onChange={handleChange}
                disabled={submitting}
              />
            </label>
          </div>
          <div className={styles.buttonRow}>
            <button type="submit" disabled={submitting}>
              {editingId ? 'Update template' : 'Create template'}
            </button>
            {editingId && (
              <button
                type="button"
                onClick={handleNewTemplate}
                disabled={submitting}
              >
                Cancel edit
              </button>
            )}
          </div>
        </form>
      </section>
    </div>
  );
}

export default TemplateManager;
