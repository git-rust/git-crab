# frozen_string_literal: true

RSpec.shared_examples 'a project reader' do
  it('reads one project', :selected) { raise 'discovery must never execute example bodies' }
end

RSpec.describe 'project access' do
  %w[owner guest].each do |role|
    context role do
      include_examples 'a project reader'
    end
  end

  it('needs provisioning', skip: true) { raise }
  it('awaits review', pending: true) { raise }
end
