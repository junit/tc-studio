import React from 'react'

export const lazyComponent = (loader: () => Promise<{ default: React.ComponentType<any> }>) => {
  if (typeof React.lazy === 'function') return React.lazy(loader)
  return (() => null) as React.ComponentType<any>
}

export const LazyBoundary = ({ children }: { children: React.ReactNode }) => {
  if (typeof React.Suspense === 'function') {
    return React.createElement(React.Suspense, { fallback: null }, children)
  }
  return <>{children}</>
}
