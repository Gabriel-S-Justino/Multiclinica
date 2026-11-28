import { afterEach, expect, test, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { IntegrationPage } from './Integrations';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

test('permite recuperar uma verificação que falhou após salvar', async () => {
  let version = 0;
  let verified = false;
  let attempts = 0;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith('/admin/queues')) return Response.json({items: []});
    if (url.endsWith('/integrations/ai/verify')) {
      expect(JSON.parse(String(options?.body)).version).toBe(version);
      attempts++;
      if (attempts === 1) return Response.json({error: {code: 'ai_provider_access_denied'}}, {status: 409});
      verified = true;
      return Response.json({status: 'credentials_verified'});
    }
    if (url.endsWith('/integrations/ai') && options?.method === 'PUT') {
      const body = JSON.parse(String(options.body));
      expect(body.version).toBe(version);
      version++;
      return Response.json({version});
    }
    if (url.endsWith('/integrations')) return Response.json({items: [{
      provider: 'ai', ai_providers: ['openai'], configured: version > 0, version,
      verification_status: verified ? 'verified' : 'not_verified', metadata: version ? {provider: 'openai', model: 'test-model'} : {},
      steps: [], pending_steps: [], health: null,
    }]});
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.stubGlobal('fetch', fetch);
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><IntegrationPage member={{id:'m', tenant_id:'t', role:'admin'}}/></MemoryRouter></QueryClientProvider>);
  fireEvent.click(await screen.findByRole('button', {name: 'Configurar IA'}));
  const section = screen.getByRole('heading', {name: /Inteligência artificial/}).closest('section')!;
  fireEvent.change(within(section).getByLabelText(/Chave da API/), {target: {value: 'synthetic-key'}});
  fireEvent.change(within(section).getByLabelText(/Identificador do modelo/), {target: {value: 'test-model'}});
  expect(within(section).getByLabelText(/Interpretações por mês/)).toHaveAttribute('max', '200000');
  fireEvent.click(within(section).getByRole('button', {name: 'Salvar e verificar'}));
  expect(await screen.findByText(/A configuração foi salva, mas a verificação/)).toBeInTheDocument();
  expect(await screen.findByText(/O provedor recusou o acesso/)).toBeInTheDocument();
  const retry = await screen.findByRole('button', {name: 'Verificar novamente'});
  await waitFor(() => expect(retry).toBeEnabled());
  const model = within(section).getByLabelText(/Identificador do modelo/);
  fireEvent.change(model, {target: {value: 'different-model'}});
  expect(retry).toBeDisabled();
  expect(screen.getByText(/Salve as alterações de provedor/)).toBeInTheDocument();
  fireEvent.change(model, {target: {value: 'test-model'}});
  expect(retry).toBeEnabled();
  fireEvent.click(retry);
  expect(await screen.findByText(/modelo salvos foram verificados/)).toBeInTheDocument();
  expect(attempts).toBe(2);
  expect(fetch.mock.calls.filter(([url]) => url.endsWith('/integrations/ai'))).toHaveLength(1);
});

test('uma alteração em outra sessão exige recarregar antes de salvar', async () => {
  const base = {provider:'ai', ai_providers:['openai'], configured:true, version:1, verification_status:'verified', metadata:{provider:'openai', model:'modelo-antigo'}, steps:[], pending_steps:[], health:null};
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    if (url.endsWith('/admin/queues')) return Response.json({items:[]});
    if (url.endsWith('/integrations')) return Response.json({items:[base]});
    throw Error(url);
  }));
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><IntegrationPage member={{id:'m', tenant_id:'t', role:'admin'}}/></MemoryRouter></QueryClientProvider>);
  const input = await screen.findByLabelText(/Identificador do modelo/);
  expect(input).toHaveValue('modelo-antigo');
  await act(async () => {client.setQueryData(['clinic','m','/integrations'], {items:[{...base, version:2, metadata:{provider:'openai',model:'modelo-novo'}}]});});
  const reload = await screen.findByRole('button', {name:'Recarregar dados'});
  expect(screen.getByRole('button', {name:'Salvar e verificar'})).toBeDisabled();
  fireEvent.click(reload);
  expect(input).toHaveValue('modelo-novo');
  expect(screen.getByRole('button', {name:'Salvar e verificar'})).toBeEnabled();
});

test('o próprio salvamento não gera alerta enquanto a verificação está em andamento', async () => {
  let version = 1;
  let finishVerification: (response: Response) => void = () => undefined;
  const verification = new Promise<Response>(resolve => { finishVerification = resolve; });
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith('/admin/queues')) return Response.json({items:[]});
    if (url.endsWith('/integrations/ai/verify')) return verification;
    if (url.endsWith('/integrations/ai') && options?.method === 'PUT') {
      version++;
      return Response.json({version, verification_status:'not_verified'});
    }
    if (url.endsWith('/integrations')) return Response.json({items:[{
      provider:'ai', ai_providers:['openai'], configured:true, version, verification_status:'verified',
      metadata:{provider:'openai', model:'modelo'}, steps:[], pending_steps:[], health:null,
    }]});
    throw Error(url);
  });
  vi.stubGlobal('fetch', fetch);
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><IntegrationPage member={{id:'m', tenant_id:'t', role:'admin'}}/></MemoryRouter></QueryClientProvider>);
  fireEvent.click(await screen.findByRole('button', {name:'Salvar e verificar'}));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.endsWith('/ai/verify'))).toBe(true));
  expect(screen.queryByText(/mudou em outra sessão/)).not.toBeInTheDocument();
  finishVerification(Response.json({status:'credentials_verified'}));
  expect(await screen.findByText(/salva e modelo verificado/)).toBeInTheDocument();
});

test('retirar o aceite desliga a IA e remove as referências ao salvar', async () => {
  let payload: Record<string, string> | undefined;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith('/admin/queues')) return Response.json({items: []});
    if (url.endsWith('/integrations/ai/verify')) return Response.json({status:'credentials_verified'});
    if (url.endsWith('/integrations/ai') && options?.method === 'PUT') {
      payload = JSON.parse(String(options.body)).credentials;
      return Response.json({version: 2});
    }
    if (url.endsWith('/integrations')) return Response.json({items: [{
      provider:'ai', ai_providers:['openai'], configured:true, version:1, verification_status:'verified',
      metadata:{provider:'openai', model:'test-model', enabled:'true', data_policy_reference:'policy', contract_reference:'contract'},
      steps:[], pending_steps:[], health:null,
    }]});
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.stubGlobal('fetch', fetch);
  const client = new QueryClient({defaultOptions: {queries: {retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><IntegrationPage member={{id:'m', tenant_id:'t', role:'admin'}}/></MemoryRouter></QueryClientProvider>);
  const consent = await screen.findByRole('checkbox', {name:/A clínica aprovou o uso/});
  const enabled = screen.getByRole('checkbox', {name:/Usar a IA no atendimento/});
  expect(enabled).toBeChecked();
  fireEvent.click(consent);
  expect(enabled).not.toBeChecked();
  expect(enabled).toBeDisabled();
  fireEvent.click(screen.getByRole('button', {name:'Salvar e verificar'}));
  await waitFor(() => expect(payload).toMatchObject({enabled:'false', data_policy_reference:'', contract_reference:''}));
});

test('o WhatsApp pode repetir a verificação da versão salva sem repetir o cadastro', async () => {
  let version = 0;
  let attempts = 0;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith('/admin/queues')) return Response.json({items:[{id:'q', name:'Fila', active:true}]});
    if (url.endsWith('/integrations/whatsapp/verify')) {
      expect(JSON.parse(String(options?.body))).toEqual({version:1});
      return ++attempts === 1
        ? Response.json({error:{code:'provider_unavailable'}},{status:503})
        : Response.json({status:'credentials_verified'});
    }
    if (url.endsWith('/integrations/whatsapp') && options?.method === 'PUT') {
      expect(JSON.parse(String(options.body)).version).toBe(0);
      return Response.json({version:++version});
    }
    if (url.endsWith('/integrations')) return Response.json({items:[{
      provider:'whatsapp', configured:version > 0, version, verification_status:attempts > 1 ? 'verified' : 'not_verified',
      metadata:version ? {phone_number_id:'100', account_id:'200', queue_id:'q', graph_version:'v25.0'} : {},
      steps:[{code:'fill_credentials',done:version > 0},{code:'verify_credentials',done:attempts > 1}],
    }]});
    throw Error(url);
  });
  vi.stubGlobal('fetch', fetch);
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><IntegrationPage member={{id:'m',tenant_id:'t',role:'admin'}}/></MemoryRouter></QueryClientProvider>);
  const save = await screen.findByRole('button',{name:'Salvar e verificar'});
  const form = save.closest('form')!;
  fireEvent.change(within(form).getAllByRole('textbox')[0],{target:{value:'100'}});
  fireEvent.change(within(form).getAllByRole('textbox')[1],{target:{value:'200'}});
  fireEvent.change(within(form).getByLabelText(/Token de acesso/),{target:{value:'fixture-access-token'}});
  fireEvent.change(within(form).getByLabelText(/Segredo do aplicativo/),{target:{value:'fixture-app-secret'}});
  fireEvent.click(save);
  expect(await screen.findByText(/dados do WhatsApp foram salvos/)).toBeInTheDocument();
  const retry = await screen.findByRole('button',{name:'Verificar novamente'});
  await waitFor(() => expect(retry).toBeEnabled());
  fireEvent.click(retry);
  await waitFor(() => expect(attempts).toBe(2));
  expect(fetch.mock.calls.filter(([url, options]) => url.endsWith('/integrations/whatsapp') && options?.method === 'PUT')).toHaveLength(1);
});
