import fs from 'node:fs';
import { pathToFileURL } from 'node:url';
import path from 'node:path';

const projectRoot = path.resolve(path.dirname(new URL(import.meta.url).pathname), '..');
const buildRoot = path.join(projectRoot, '.tests-dist');

const aliasEntries = [
  ['@components/', 'components/'],
  ['@features/', 'features/'],
  ['@pages/', 'pages/'],
  ['@router/', 'router/'],
  ['@services/', 'services/'],
  ['@store/', 'store/'],
  ['@styles/', 'styles/'],
  ['@utils/', 'utils/']
];

const resolveWithExtension = (filePath) => {
  if (fs.existsSync(filePath)) {
    const stats = fs.statSync(filePath);
    if (stats.isDirectory()) {
      const withIndex = path.join(filePath, 'index.js');
      if (fs.existsSync(withIndex)) {
        return withIndex;
      }
    }
    return filePath;
  }
  if (path.extname(filePath)) {
    return filePath;
  }
  const withJs = `${filePath}.js`;
  if (fs.existsSync(withJs)) {
    return withJs;
  }
  const withIndex = path.join(filePath, 'index.js');
  if (fs.existsSync(withIndex)) {
    return withIndex;
  }
  return filePath;
};

export async function resolve(specifier, context, defaultResolve) {
  if (specifier.endsWith('.css')) {
    const stubPath = pathToFileURL(path.join(projectRoot, 'tests', 'css-stub.mjs'));
    return defaultResolve(stubPath.href, context);
  }
  if (specifier === '@reduxjs/toolkit') {
    const shimPath = pathToFileURL(path.join(projectRoot, 'tests', 'rtk-shim.mjs'));
    return defaultResolve(shimPath.href, context);
  }
  if (specifier.startsWith('./') || specifier.startsWith('../')) {
    if (!context.parentURL) {
      return defaultResolve(specifier, context);
    }
    const parentPath = path.dirname(new URL(context.parentURL).pathname);
    const candidate = path.join(parentPath, specifier);
    const resolvedPath = resolveWithExtension(candidate);
    if (resolvedPath !== candidate || fs.existsSync(candidate)) {
      const url = pathToFileURL(resolvedPath);
      return defaultResolve(url.href, context);
    }
  }
  for (const [prefix, relative] of aliasEntries) {
    if (specifier.startsWith(prefix)) {
      const remainder = specifier.slice(prefix.length);
      const targetPath = resolveWithExtension(path.join(buildRoot, relative, remainder));
      const url = pathToFileURL(targetPath);
      return defaultResolve(url.href, context);
    }
  }
  return defaultResolve(specifier, context);
}
